"""The account each session should run on, and the word that starts it there.

A person with more than one subscription starts sessions with a word of their
own - a shell function, an alias, a script: `workclaude --resume <id>`. A
restart that types `claude --resume <id>` puts the session on another account,
and nothing says so. So ccwho keeps one record a session: the account it should
run on (a token's fingerprint, or its config dir) and the word that started it.
The word is read in the shell's history, kept in ~/.ccwho only, and ccwho does
not know what it does.

The one rule: not known is a good answer, a wrong word is not. A line teaches
a word only when it started the process that runs now, in a form that leaves
no doubt. Where two facts disagree, nothing is learned.

Stdlib only, and no import of ccwho's: the engine reads this module first.
"""
import bisect
import contextlib
import fcntl
import functools
import json
import os
import re
import shlex
import shutil
import tempfile
import time

KEEP_SECONDS = 90 * 86400       # a session not seen for this long is forgotten
RESTART_WINDOW = 1800           # a claude this soon after a restart was not chosen by a person
SLOW_LAUNCHER = 60              # a launcher may ask a password manager before it starts claude
READ_AT_MOST = 4 * 1024 * 1024  # some 100,000 commands; read in under a second
LONGEST_LINE = 4096             # a longer one is pasted text: only its start is looked at
LOCK_SECONDS = 1.0

_ID = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]{7,63}\Z")
_WORD = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}\Z")
_VALUE = re.compile(r"[A-Za-z0-9_.:\[\]-]{1,64}\Z")
_FP = re.compile(r"[0-9a-f]{16}\Z")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
# no quote, no escape, and && with a space on each side: split() reads it as a shell does
_SIMPLE = re.compile(r"[^'\"\\();<>|&]*(?:\s&&\s[^'\"\\();<>|&]*)*\Z")
_ASSIGN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)\Z", re.S)
_OPTS = ("--model", "--permission-mode", "--effort")
# what says which account a claude spends
_ACCOUNT_VARS = ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY",
                 "ANTHROPIC_AUTH_TOKEN")
# words in front of a command that leave its account as it is
_THROUGH = ("command", "exec", "time", "nohup", "caffeinate", "nocorrect", "noglob")
_CORE_BIN = "/bin:/usr/bin:/sbin:/usr/sbin"
_MORE_BIN = "/opt/homebrew/bin:/usr/local/bin:/opt/local/bin"
_NOT_A_LAUNCHER = frozenset(
    "cd pushd popd dirs pwd fg bg jobs wait exit logout clear history r rehash reload source export"
    " unset alias which type ccwho rex git codex".split())
# a line worth a closer look: a word alone with the options a launcher takes...
_SHORT = re.compile(r"\s*(?:cd\s[^\n]*&&\s*)?[\w.-]+(?:\s+--(?:model|permission-mode|effort)[=\s]\s*\S+)*\s*\Z")
_MAY_RUN_CLAUDE = re.compile(r"(?:^|[\s/;&|(])claude(?:\s|\Z)")
_RESUMES = re.compile(r"\s(?:--resume|-r)[=\s]")         # ...or one that resumes
_RESUMES_ID = re.compile(r"\s--resume[=\s]\s*([0-9A-Za-z][0-9A-Za-z_-]{7,63})(?=\s|\Z)")


# ------------------------------------------------------------ what a line says

@functools.lru_cache(maxsize=4096)
def _program(word, path):
    """Is this word a program of the Mac's own? Not somebody's launcher, then."""
    return word in _NOT_A_LAUNCHER or shutil.which(word, path=path) is not None


def _session_arg(args):
    """(the session ids a command's arguments resume, every one of them)."""
    out = []
    for i, a in enumerate(args):
        if a in ("--resume", "-r"):
            out.append(args[i + 1] if i + 1 < len(args) else "")
        elif a.startswith("--resume="):
            out.append(a.split("=", 1)[1])
    return out


def _clear(words):
    """(word, options, session id, config dir) of a command in one of the two
    forms that leave no doubt, or None."""
    conf = None
    if words and (m := _ASSIGN.match(words[0])):
        if m.group(1) != "CLAUDE_CONFIG_DIR":
            return None
        conf, words = m.group(2), words[1:]
    if not words or not _WORD.match(words[0]) or _program(words[0], _CORE_BIN):
        return None
    word, args, opts, sid, i = words[0], words[1:], [], "", 0
    while i < len(args):
        name, eq, value = args[i].partition("=")
        if name not in _OPTS + ("--resume", "-r") or (eq and name == "-r"):
            return None
        if not eq:
            i += 1
            value = args[i] if i < len(args) else ""
        if name in _OPTS:
            if not _VALUE.match(value) or value.startswith("-") or name in opts[::2]:
                return None
            opts += [name, value]
        elif sid or not _ID.match(value):
            return None
        else:
            sid = value
        i += 1
    return word, opts, sid, conf


def _long_line(text):
    """parse_line of a line with pasted text in it: shlex takes seconds to
    read one. Never clear."""
    word = text.split(None, 1)[0]
    found = _RESUMES_ID.search(text)
    sid = found.group(1) if found else ""
    if os.path.basename(word) == "claude":
        return {"kind": "plain", "word": "claude", "opts": [], "resume": sid, "conf": None}
    if sid and not _program(word, _CORE_BIN):
        return {"kind": "unclear", "word": "", "opts": [], "resume": sid, "conf": None}
    return None


def parse_line(text):
    """What one line of a shell says of a Claude Code session it started, or
    None: {"kind", "word", "opts", "resume", "conf"}.

    "clear": a word, perhaps with the options kept (_OPTS) and the id of the
    session it resumes, after an optional `cd <dir> &&`. "plain": claude itself,
    whatever else the line holds, with no account named on it. "unclear": it
    resumes a session in a way that may reach any account. Only the word, the
    options, the id and a CLAUDE_CONFIG_DIR leave the line: never the rest."""
    if len(text) > LONGEST_LINE:
        return _long_line(text)
    try:
        if _SIMPLE.match(text):
            words = text.split()
        else:
            lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
            lexer.commenters, lexer.whitespace_split = "", True
            words = list(lexer)
    except ValueError:
        return None
    if not words:
        return None
    rest = words[3:] if len(words) > 3 and words[0] == "cd" and words[2] == "&&" else words
    got = _clear(rest)
    if got:
        word, opts, sid, conf = got
        plain = word == "claude"
        return {"kind": "plain" if plain else "clear", "word": word,
                "opts": [] if plain else opts, "resume": sid, "conf": conf}
    # not one of the two forms: which part of it runs, or resumes, a claude?
    parts, named = [[]], set()
    for w in words:
        if w and not w.strip("();<>|&"):
            parts.append([])
        else:
            parts[-1].append(w)
        m = _ASSIGN.match(w)
        named |= {m.group(1)} & set(_ACCOUNT_VARS) if m else set()
    unclear = None
    for part in parts:
        sids = [s for s in _session_arg(part) if _ID.match(s)]
        at = 0
        while at < len(part) and (_ASSIGN.match(part[at]) or part[at] in _THROUGH
                                  or (at and part[at].startswith("-"))):
            at += 1
        word = part[at] if at < len(part) else ""
        if os.path.basename(word) == "claude" and not named and len(sids) < 2:
            return {"kind": "plain", "word": "claude", "opts": [],
                    "resume": sids[0] if sids else "", "conf": None}
        # -r is an option of many programs: only --resume is a resume here
        sids = [s for s in _session_arg([w for w in part if w != "-r"]) if _ID.match(s)] or (
            sids if os.path.basename(word) == "claude" else [])
        # `cc --resume <id>`: an alias may have the name of a program of the Mac's
        named_so = part[at + 1:at + 2] == ["--resume"] and word not in ("echo", "printf")
        if sids and unclear is None and (named_so or not _program(word, _CORE_BIN)):
            unclear = {"kind": "unclear", "word": "", "opts": [], "resume": sids[0], "conf": None}
    return unclear


# ----------------------------------------------------------------- the history

class History:
    """What a shell's history says: `resumes`, session id -> [(time, line said)]
    oldest first; `shorts`, the same of the lines that name no session; `proven`,
    the words seen to take `--resume <id>`. No line is kept, only what it said."""

    def __init__(self, pairs):
        self.resumes, self.shorts, self.proven = {}, [], set()
        read = {}                   # a history says the same thing many times
        for at, text in pairs:
            if text not in read:
                near = _RESUMES.search(text) or _SHORT.match(text) or _MAY_RUN_CLAUDE.search(text)
                read[text] = parse_line(text) if near else None
            said = read[text]
            if said is None:
                continue
            if said["resume"]:
                self.resumes.setdefault(said["resume"], []).append((at, said))
                if said["kind"] == "clear":
                    self.proven.add(said["word"])
            elif said["kind"] != "unclear":
                self.shorts.append((at, said))
        for lines in (*self.resumes.values(), self.shorts):
            lines.sort(key=lambda x: x[0])
        self._times = [at for at, _ in self.shorts]

    def at(self, second):
        """What the lines of one second said, those that name no session."""
        lo = bisect.bisect_left(self._times, second)
        return [s for _, s in self.shorts[lo:bisect.bisect_right(self._times, second)]]


_ZSH = re.compile(rb": (\d{1,12}):\d+;(.*)\Z", re.S)


def read_history(path, limit=READ_AT_MOST):
    """The history in this file, or None: it cannot be read, or has no times.
    Of a long file the last `limit` bytes."""
    try:
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            fh.seek(max(0, size - limit))
            data = fh.read(limit)
    except OSError:
        return None
    if size > limit:
        data = data[data.find(b"\n") + 1:]
    pairs = _fish(data) if data.startswith(b"- cmd: ") or b"\n- cmd: " in data[:65536] else _zsh(data)
    return History(pairs) if pairs else None


def _zsh(data):
    """zsh's EXTENDED_HISTORY. It writes some bytes as 0x83 and the byte ^ 32,
    and a line over several rows with a backslash before each break."""
    data = re.sub(rb"\x83(.)", lambda m: bytes([m.group(1)[0] ^ 32]), data, flags=re.S)
    out, rows = [], data.split(b"\n")
    i = 0
    while i < len(rows):
        line = rows[i]
        while line.endswith(b"\\") and i + 1 < len(rows):
            i += 1
            line = line[:-1] + b" " + rows[i]
        m = _ZSH.match(line)
        if m:
            out.append((int(m.group(1)), m.group(2).decode("utf-8", "replace")))
        i += 1
    return out


def _fish(data):
    """fish's own file, as its documentation gives it."""
    out, cmd = [], None
    for row in data.decode("utf-8", "replace").split("\n"):
        if row.startswith("- cmd: "):
            cmd = re.sub(r"\\(.)", lambda m: " " if m.group(1) == "n" else m.group(1), row[7:])
        elif row.startswith("  when: ") and cmd is not None and row[8:].strip().isdigit():
            out.append((int(row[8:]), cmd))
            cmd = None
    return out


def history_file(env, home, shell, exists=os.path.isfile):
    """The history of the person's shell, or None. No shell is started to ask:
    that would run their start files. bash keeps no times: nothing to learn."""
    kind = os.path.basename(shell or "")
    if kind == "bash":
        return None
    if kind == "fish":
        names = [os.path.join(env.get("XDG_DATA_HOME") or os.path.join(home, ".local/share"),
                              "fish", "fish_history")]
    else:
        names = [env.get("HISTFILE"), env.get("ZDOTDIR") and os.path.join(env["ZDOTDIR"], ".zsh_history"),
                 *(os.path.join(home, n) for n in (".zsh_history", ".zhistory", ".histfile"))]
    return next((n for n in names if n and exists(n)), None)


# ------------------------------------------------------- what changes a record

def _key(auth):
    """What tells two accounts apart: a token wins over the login of its dir."""
    return ("token", auth["token_fp"]) if auth["token_fp"] else ("dir", auth["config_dir"])


def _same(a, b):
    return a is not None and b is not None and _key(a) == _key(b)


def moved(rec, auth):
    """Does the session run on another account than it should? An account that
    is not known, on either side, says nothing."""
    return bool(rec) and rec["auth"] is not None and auth is not None and not _same(rec["auth"], auth)


def accounts(recs):
    """The accounts these records name, where one should run or does."""
    return {_key(a) for r in recs for a in (r["auth"], r.get("on")) if a}


def _resumed(args):
    """The session a claude process was started to resume: its id, "?" for
    another way to say one (a name, --continue), None for a new session."""
    words = (args or "").split()[1:]
    got = _session_arg(words)
    if got:
        return got[0] if _ID.match(got[0]) else "?"
    return "?" if "--continue" in words or "-c" in words else None


def _typed_by_a_program(args):
    """`claude --resume <id>` and no more: what Rex, iTerm2 and ccwho type."""
    words = (args or "").replace("--resume=", "--resume ").split()[1:]
    return len(words) == 2 and words[0] == "--resume" and bool(_UUID.match(words[1]))


def _started_by(p, h, procs):
    """What the line that started this process said, or None: none did, or two
    fit it as well. A launcher that picks its own session: kind "own"."""
    arg, start = _resumed(p["args"]), p["start"]
    if arg not in (None, "?"):
        lines = [(at, s) for at, s in h.resumes.get(arg, ()) if at <= start]
        if lines and start - lines[-1][0] <= SLOW_LAUNCHER:
            last = [s for at, s in lines if at == lines[-1][0]]
            return last[0] if all(s == last[0] for s in last) else None
    if _typed_by_a_program(p["args"]):
        return None             # a launcher that picks its session says more, or a name
    # a line that names no session: the same second, or the one before
    for back in (0, 1):
        fits = [s for s in h.at(start - back)
                if (s["kind"] == "plain" or s["word"] in h.proven if arg is None else
                    s["kind"] == "clear" and s["word"] not in h.proven
                    and not _program(s["word"], _CORE_BIN + ":" + _MORE_BIN))]
        if not fits:
            continue
        # one line starts one process: of two that it fits, which is not known
        rivals = sum(1 for q in procs if q.get("terminal") and start - back <= q["start"] <= start
                     and (_resumed(q["args"]) is None) == (arg is None))
        if rivals > 1 or any(s != fits[0] for s in fits):
            return None
        return dict(fits[0], kind="own") if arg is not None else fits[0]
    return None


def _record(p, auth, word="", opts=(), own=False, by="seen", tied=False, **more):
    return dict({"auth": auth, "word": word, "opts": list(opts), "own": own, "by": by,
                 "pid": p["pid"] if p else 0, "start": p["start"] if p else 0, "tied": tied}, **more)


def keep(rec, p):
    """The person says the present account is the right one."""
    return _record(p, p["auth"], "" if p["auth"]["token_fp"] or p["auth"]["config_dir"] else "claude",
                   by="kept", tied=True)


def _word_accounts(recs):
    """word -> the account it gave in the newest session it was seen to start."""
    out = {}
    for rec in sorted(recs.values(), key=lambda r: r["start"]):
        if rec["by"] == "line" and rec["word"] not in ("", "claude") and not rec["own"] and rec["auth"]:
            out[rec["word"]] = rec["auth"]
    return out


def _first_look(sid, p, h, words, spent, account_id, plain=False):
    """A session seen for the first time. The newest line of a launcher that
    names it gives the word - when what that word reaches in other sessions is
    the account this one is known to have spent. Else it is held: its account
    and its word are not known. No such line: the account it runs on now."""
    lines = [s for _, s in h.resumes.get(sid, ()) if s["kind"] != "plain"]
    if not lines:
        # a token may have been exported by hand, in that one terminal: that
        # plain claude had it does not say that another one will (_settled)
        word = "claude" if plain and not p["auth"]["token_fp"] else ""
        return _record(p, p["auth"], word, tied=plain) if p else None
    said = lines[-1]
    auth = words.get(said["word"]) if said["kind"] == "clear" else None
    if auth and ((p and _same(auth, p["auth"]))
                 or (account_id and account_id(auth) in (spent or {}).get(sid, ()))):
        return _record(p, auth, said["word"], said["opts"], by="look", tied=plain)
    return _record(p, None, by="held", tied=plain, maybe=said["word"])


def _renewed(rec, p, shell_fp, typed):
    """Plain claude reached one token, and now reaches another: you made the
    token new. Not when a launcher of yours is known for it."""
    if not rec["auth"] or _same(rec["auth"], p["auth"]):
        return False
    return bool(rec["auth"]["token_fp"] and p["auth"]["token_fp"]) and (
        (typed and not rec["word"]) or (rec["word"] == "claude" and _reaches(p, shell_fp)))


def _reaches(p, shell_fp):
    """Does a plain claude in a new shell get this process's token? Yes when the
    shell ccwho runs in has it too, in another terminal."""
    return bool(shell_fp) and p.get("apart") is True and p["auth"]["token_fp"] == shell_fp


def _settled(rec, p, shell_fp):
    """The record with what the process that runs says of it."""
    rec, same = dict(rec), _same(rec["auth"], p["auth"])
    rec.pop("on", None)
    if same:
        rec["auth"] = p["auth"]     # a token may be used in another config dir
    else:
        rec["on"] = p["auth"]
    if rec["auth"] and rec["auth"]["token_fp"] and not rec["own"]:
        if rec["word"] == "claude" and not same:
            rec["word"] = ""        # it did not reach that account
        elif not rec["word"] and same and _reaches(p, shell_fp):
            rec["word"] = "claude"
    return rec


def _judge(rec, p, line, twin, shell_fp=""):
    """The record after its session was seen in a new process, or with a line
    now known to have started it."""
    now = dict(rec, pid=p["pid"], start=p["start"], tied=False)
    if twin:                        # it went on in a process another session was in
        return dict(now, tied=True)
    if _renewed(rec, p, shell_fp, line is not None and line["kind"] == "plain"):
        return dict(now, auth=p["auth"], tied=line is not None)
    if line is None:
        return now
    conf, kind = line["conf"], line["kind"]
    # a config dir typed in front: ccwho types the record's own there, and a
    # launcher's is the one its process has. Any other is the person's choice
    its = rec["auth"] if kind == "plain" else p["auth"]
    if conf is not None and conf != (its or {}).get("config_dir"):
        return _record(p, p["auth"], by="line", tied=True)
    if kind == "own":
        return (now if rec["word"] and not rec["own"] else
                _record(p, p["auth"], line["word"], own=True, by="line", tied=True))
    if kind == "plain":
        # what ccwho types is the same bytes: it says nothing of the account -
        # but it does say that plain claude reaches the one it should be on
        learned = not rec["word"] and not p["auth"]["token_fp"] and _same(rec["auth"], p["auth"])
        return dict(now, tied=True, **({"word": "claude"} if learned else {}))
    # a clear line's word; an unclear one has none
    return _record(p, p["auth"], line["word"], line["opts"], by="line", tied=True)


def scan(recs, procs, h, now=None, restarts=(), spent=None, account_id=None, shell_fp=""):
    """The records after one look at the sessions that run. Pure.

    procs: session id -> its process: {"pid", "start" (seconds), "auth" (None:
    could not be read), "args", "terminal" (not one a program runs)}. h: the
    History, None where there is none. restarts: when the Mac, and Rex's
    server, started. spent: session id -> the accounts its usage readings name,
    as account_id(auth) names one. shell_fp: the token this shell exports; a
    process with "apart" runs in another terminal than this shell."""
    now = time.time() if now is None else now
    out, later = dict(recs), {}
    twins = {(r["pid"], r["start"]): sid for sid, r in recs.items() if r["pid"]}
    for sid, p in procs.items():
        rec = recs.get(sid)
        if p["auth"] is None:
            continue                # not read: it decides nothing
        here = rec is not None and (rec["pid"], rec["start"]) == (p["pid"], p["start"])
        if here and rec["tied"]:
            if rec["by"] == "held" and h is not None:
                later[sid] = True
            continue
        twin = recs.get(twins.get((p["pid"], p["start"]))) if not here else None
        if rec is None and twin:    # /clear: the same process, a new id
            own = twin["own"]
            out[sid] = dict(twin, word="" if own else twin["word"], own=False)
            continue
        if h is None:
            if rec is None:
                out[sid] = _record(p, p["auth"])
            elif not here:
                soon = any(up is not None and 0 <= p["start"] - up <= RESTART_WINDOW for up in restarts)
                out[sid] = (dict(rec, pid=p["pid"], start=p["start"], tied=False,
                                 **({"auth": p["auth"]} if _renewed(rec, p, shell_fp, False) else {}))
                            if soon or _same(rec["auth"], p["auth"]) else _record(p, p["auth"]))
            continue
        line = _started_by(p, h, procs.values())
        if rec is None and (line is None or line["kind"] == "plain"):
            later[sid] = line is not None
        elif rec is None:
            out[sid] = _judge(_record(p, None), p, line, None)
        else:
            out[sid] = _judge(rec, p, line, twin, shell_fp)
            if out[sid]["by"] == "held":
                later[sid] = out[sid]["tied"]
    if later:
        words = _word_accounts(out)
        for sid, plain in later.items():
            got = _first_look(sid, procs[sid], h, words, spent, account_id, plain)
            seen = out.get(sid, {}).get("seen")
            out[sid] = dict(got, seen=seen) if seen else got
    for sid, p in procs.items():
        if sid in out and p["auth"] is not None:
            out[sid] = _settled(out[sid], p, shell_fp)
        if sid in out and procs[sid]["auth"] is not None and now - out[sid].get("seen", 0) > 86400:
            out[sid] = dict(out[sid], seen=int(now))
    return {sid: r for sid, r in out.items()
            if sid in procs or now - r.get("seen", now) <= KEEP_SECONDS}


def ended(sid, recs, h, spent=None, account_id=None):
    """The record of a session that does not run: its own, else a first look at
    the history. None: nothing says it ran on another account."""
    if sid in recs or h is None:
        return recs.get(sid)
    return _first_look(sid, None, h, _word_accounts(recs), spent, account_id)


# --------------------------------------------------------------- what is typed

def why_held(rec):
    """Why ccwho does not start this session itself, or "": "own" (its launcher
    picks the session), "word" (a token account, and no word known), "account"
    (neither is known)."""
    if not rec:
        return ""
    if rec["own"]:
        return "own"
    if rec["word"]:
        return ""
    if rec["auth"] is None:
        return "account"
    return "word" if rec["auth"]["token_fp"] else ""


def words(rec):
    """The word and its options as a shell line has them; claude when none is
    known, "" when it is held. The word is not quoted: a quoted alias does not
    expand, and _WORD leaves nothing to quote."""
    if why_held(rec):
        return ""
    if not rec or rec["word"] in ("", "claude"):
        return "claude"
    return " ".join([rec["word"], *(shlex.quote(o) for o in rec["opts"])])


def env(config_dir):
    return f"CLAUDE_CONFIG_DIR={shlex.quote(config_dir)} " if config_dir else ""


# ---------------------------------------------------------------- what is kept

def path(d):
    return os.path.join(d, "starts.json")


def _off_path(d):
    return os.path.join(d, "no-history")


def is_off(d):
    """`ccwho setup --no-history`: on disk, for the autosave job too."""
    return os.path.exists(_off_path(d))


def clean(v):
    """A record off disk with only what may be in one, or None. What it holds
    goes into a shell line: every value is checked each time it is read."""
    if not isinstance(v, dict):
        return None
    word, opts, maybe = v.get("word", ""), v.get("opts", []), v.get("maybe", "")
    auth, on = v.get("auth"), v.get("on")
    if any(a is not None and not (
            isinstance(a, dict) and isinstance(a.get("token_fp"), str)
            and (not a["token_fp"] or _FP.match(a["token_fp"]))
            and isinstance(a.get("config_dir"), str)) for a in (auth, on)):
        return None
    if any(not isinstance(w, str) or (w and not _WORD.match(w)) for w in (word, maybe)):
        return None
    if not isinstance(opts, list) or len(opts) % 2 or any(
            not isinstance(o, str) for o in opts) or any(
            n not in _OPTS or not _VALUE.match(x) or x.startswith("-")
            for n, x in zip(opts[::2], opts[1::2])):
        return None
    flags = [v.get(k, False) for k in ("own", "tied")]
    numbers = [v.get(k, 0) for k in ("pid", "start", "seen")]
    if any(not isinstance(f, bool) for f in flags) or any(
            isinstance(n, bool) or not isinstance(n, (int, float)) for n in numbers):
        return None
    out = {"auth": auth and {"token_fp": auth["token_fp"], "config_dir": auth["config_dir"]},
           "word": word, "opts": list(opts), "own": flags[0],
           "by": v["by"] if isinstance(v.get("by"), str) else "seen",
           "pid": numbers[0], "start": numbers[1], "tied": flags[1]}
    if on:
        out["on"] = {"token_fp": on["token_fp"], "config_dir": on["config_dir"]}
    if "maybe" in v:
        out["maybe"] = maybe
    if "seen" in v:
        out["seen"] = v["seen"]
    return out


def read_json(p):
    """The JSON in a file, or None. Never raises."""
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError, RecursionError):
        return None


_SAVE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{4}\.json\Z")


def _saves(d):
    try:
        return sorted(n for n in os.listdir(os.path.join(d, "restore")) if _SAVE.match(n))
    except OSError:
        return []


def load(d):
    """session id -> its record. A file that is gone or damaged is taken from
    the newest save, which holds a copy. Never raises."""
    data = read_json(path(d))
    got = data.get("sessions") if isinstance(data, dict) else None
    if not isinstance(got, dict):
        names = _saves(d)
        man = read_json(os.path.join(d, "restore", names[-1])) if names else None
        rows = man.get("sessions") if isinstance(man, dict) else None
        got = {e["sessionId"]: e.get("start") for e in (rows if isinstance(rows, list) else ())
               if isinstance(e, dict) and isinstance(e.get("sessionId"), str)}
    out = {sid: clean(v) for sid, v in got.items() if _ID.match(sid)}
    return {sid: v for sid, v in out.items() if v}


def _put(p, data):
    """A whole file or the old one, 0600."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".starts-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def write(d, recs):
    _put(path(d), {"version": 1, "sessions": recs})


@contextlib.contextmanager
def _locked(d, wait=LOCK_SECONDS):
    """One writer at a time: the list, the autosave job and every command scan.
    Yields False when another still has it after `wait`."""
    os.makedirs(d, exist_ok=True)
    fd = os.open(os.path.join(d, ".starts.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        end, held = time.monotonic() + wait, False
        while not held:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
            except BlockingIOError:
                if time.monotonic() >= end:
                    break
                time.sleep(0.01)
        yield held
    finally:
        os.close(fd)


def update(d, change):
    """Write what change(records) makes of the records on disk now. False: another
    writer had them all the while, and nothing was written."""
    with _locked(d) as held:
        if not held:
            return False
        was = load(d)
        new = change(dict(was))
        if new != was or not os.path.exists(path(d)):
            write(d, new)
        return True


def _wordless(rec):
    return dict({k: v for k, v in rec.items() if k != "maybe"}, opts=[], own=False,
                word="claude" if rec["word"] == "claude" else "")


def turn(d, on):
    """The history read again, or never more: then what it taught goes, here
    and in every save. The accounts stay, and what was not certain stays so:
    it is held, as before. False when it could not be done."""
    if on:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(_off_path(d))
        return True
    with _locked(d) as held:
        if not held:
            return False
        with open(_off_path(d), "w"):
            pass
        write(d, {sid: _wordless(r) for sid, r in load(d).items()})
        for name in _saves(d):
            p = os.path.join(d, "restore", name)
            man = read_json(p)
            rows = man.get("sessions") if isinstance(man, dict) else None
            held_any = False
            for e in rows if isinstance(rows, list) else ():
                if isinstance(e, dict) and "start" in e:
                    rec = clean(e["start"])
                    e["start"] = _wordless(rec) if rec else None
                    held_any = True
            if held_any:
                _put(p, man)
        return True
