#!/usr/bin/env python3
"""What the machine says about sessions and their processes, decided without
touching it.

Pure, like ccwho_brief: no subprocess, no clock, no file reads. The engine
gathers the facts (sysctl, ps, the session files) and hands them here, so the
rules that decide which sessions are live, and which environment values may
leave a read, are tested against exact inputs rather than against whatever this
machine runs today.
"""
from __future__ import annotations

import hashlib
import posixpath
import re
import unicodedata
import shlex
import struct

# The only environment variables ccwho ever keeps. Two ids (which session started
# a process) and two folder paths (where that session's files live). An
# environment also holds tokens and keys, and ccwho's output is read by LLMs:
# anything not named here is dropped inside parse_procargs and goes nowhere.
ENV_KEYS = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID",
            "CLAUDE_CONFIG_DIR", "CODEX_HOME", "CLAUDE_PID")


def parse_procargs(buf):
    """The allowlisted variables in a KERN_PROCARGS2 buffer; None if unreadable.

    Layout: argc (int), the exec path, NUL padding, argv, then the environment.
    Keys are taken from every string after the exec path, not only after argc
    arguments: a node process that sets process.title overwrites argv in place
    while the kernel keeps the old argc, so counting arguments lands inside the
    environment. A string counts only if it STARTS with `KEY=` - one that merely
    mentions a key is an argument. Never raises, and never puts buffer contents
    into anything it returns: the rest of the buffer may be secrets.
    """
    parts = _procargs_strings(buf)
    if parts is None:
        return None
    chunks, argc = parts
    wanted = tuple(k.encode() + b"=" for k in ENV_KEYS)
    out = {}
    for chunk in chunks:
        for prefix in wanted:
            if chunk.startswith(prefix):
                out[prefix[:-1].decode()] = chunk[len(prefix):].decode("utf-8", "replace")
    return out if out else _nothing_found(chunks, argc)


def _procargs_strings(buf):
    """(every string after the exec path, argc), or None for a buffer that is
    not a KERN_PROCARGS2 answer."""
    if not isinstance(buf, (bytes, bytearray)) or len(buf) < 4:
        return None
    (argc,) = struct.unpack_from("i", buf, 0)
    end = buf.find(b"\0", 4)
    if argc < 0 or end < 0:
        return None
    return buf[end:].split(b"\0"), argc


def _nothing_found(chunks, argc):
    """{} when the environment is there and holds no key; None when it is hidden.

    macOS hands back nothing after argv for its own binaries (/bin/zsh,
    /bin/cat): that environment is unknown, not empty. Only here is argv
    walked by argc: where a rewritten title makes the walk eat the
    environment, the answer is "unknown" - never a key lost."""
    return {} if any(_after_argv(chunks, argc)) else None


def _after_argv(chunks, argc):
    """The strings past argc arguments: the environment, unless a rewritten
    title moved it (then this lands past it, and is empty)."""
    first = next((i for i, c in enumerate(chunks) if c), len(chunks))
    return chunks[first + argc:]


def token_fingerprint(token):
    """How ccwho names a token account: sha256, 16 hex. The token is never kept."""
    return hashlib.sha256(token.encode()).hexdigest()[:16]


_TOKEN_KEY = b"CLAUDE_CODE_OAUTH_TOKEN="
_CONFIG_KEY = b"CLAUDE_CONFIG_DIR="


def parse_auth(buf):
    """Which account a claude process spends, from its KERN_PROCARGS2 buffer:
    {"token_fp": ..., "config_dir": ...}, each only when set; None if unreadable.

    Claude Code gives its statusLine no CLAUDE_CODE_OAUTH_TOKEN (#28), so the
    token is read from the claude itself. It is hashed here and nothing else of
    it leaves: the result holds the fingerprint, never the token. The first
    entry of a key wins, as getenv sees it. Keys are looked for past argv, so an
    argument that looks like one is not taken; only when a rewritten title moved
    the environment out of that walk (nothing is past argv) is every string read.
    Never raises.
    """
    parts = _procargs_strings(buf)
    if parts is None:
        return None
    chunks, argc = parts
    out = {}
    env = _after_argv(chunks, argc)
    for chunk in env if any(env) else chunks:
        if chunk.startswith(_TOKEN_KEY) and "token_fp" not in out:
            token = chunk[len(_TOKEN_KEY):].decode("utf-8", "replace")
            out["token_fp"] = token_fingerprint(token) if token else None
        elif chunk.startswith(_CONFIG_KEY) and "config_dir" not in out:
            out["config_dir"] = chunk[len(_CONFIG_KEY):].decode("utf-8", "replace") or None
    out = {k: v for k, v in out.items() if v}
    if out or any(chunk.startswith((_TOKEN_KEY, _CONFIG_KEY)) for chunk in chunks):
        return out
    return _nothing_found(chunks, argc)


_PANE_KEY = b"ITERM_SESSION_ID="
# iTerm2's own shape, w<window>t<tab>p<pane>:<unique id>: anything else is not
# a pane id a restore could find again
_ITERM_PANE = re.compile(rb"w\d+t\d+p\d+:([0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12})")


def parse_iterm_pane(buf):
    """The iTerm2 pane a process runs in, from its KERN_PROCARGS2 buffer: the
    unique id in its ITERM_SESSION_ID, which iTerm2 sets in every session it
    starts and AppleScript calls `unique id`. "" when the environment names
    none (or not in iTerm2's shape); None if it is unreadable or hidden.

    No Apple Event: a save learns each pane even while iTerm2 is not asked
    (2026-10-03, a stuck gate: 9 of 12 sessions saved with no pane). The first
    entry wins, as getenv sees it; only the id leaves. Never raises."""
    parts = _procargs_strings(buf)
    if parts is None:
        return None
    chunks, argc = parts
    env = _after_argv(chunks, argc)
    for chunk in env if any(env) else chunks:
        if chunk.startswith(_PANE_KEY):
            m = _ITERM_PANE.fullmatch(chunk[len(_PANE_KEY):])
            return m.group(1).decode() if m else ""
    return "" if any(env) else None


_BLOCK_KEY = b"REX_BLOCK="
_REX_BLOCK = re.compile(rb"block:[\w-]{1,64}")


def parse_rex_block(buf):
    """The Rex pane named in a process's environment, from its KERN_PROCARGS2
    buffer: its id, "" when none is (or not in Rex's shape), None if it is
    unreadable or hidden. The first entry wins, as getenv sees it; only the id
    leaves. Inherited, so it is where to look first, never proof. Never raises."""
    parts = _procargs_strings(buf)
    if parts is None:
        return None
    chunks, argc = parts
    env = _after_argv(chunks, argc)
    for chunk in env if any(env) else chunks:
        if chunk.startswith(_BLOCK_KEY):
            m = _REX_BLOCK.fullmatch(chunk[len(_BLOCK_KEY):])
            return m.group(0).decode() if m else ""
    return "" if any(env) else None


# Control characters (C0, DEL, C1): escape sequences that retitle a window or
# repaint a list. Nothing ccwho prints or saves from these sources may carry one.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


# what may stay: a line break and a tab start no escape sequence, and a recap
# is paragraphs
_UNPRINTABLE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def printable(text):
    """`text` with every character that could start an escape sequence as `?`."""
    return _UNPRINTABLE.sub("?", text)


def config_dirs(process_dirs, roots):
    """Every Claude Code config dir to look in: the known roots first, then any a
    running session names for itself. `claude agents --json` sees only ONE of
    them, so a session in an isolated dir is otherwise never listed at all.

    A dir a process names is taken only when absolute: `work` or `~/x` would be
    resolved against ccwho's own directory, not the session's.
    """
    seen, out = set(), []
    # it is printed (rows, attach and resume lines) and saved (manifests): an
    # absolute path with no control characters, or nothing
    named = [d for d in (process_dirs or []) if isinstance(d, str)
             and d.startswith("/") and not _CONTROL.search(d)]
    for d in list(roots or []) + named:
        if not d:
            continue
        d = d.rstrip("/") or "/"
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out


def _norm(start):
    return " ".join((start or "").split())


_KIND = {"bg": "background"}

# What a session id looks like. It goes on to be a glob pattern (the transcript
# lookup) and an argument in a printed command, and these files come from dirs
# that other processes name - so anything else is not a session id.
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_TEXT_FIELDS = ("procStart", "cwd", "name", "status", "kind", "jobId", "configDir",
                "waitingFor")
# The file says `shell` while a session runs a shell command; the agents feed
# says `busy` for the same session (measured). Rows read the same either way.
_STATUS = {"shell": "busy"}


def entry_problem(e):
    """Why a session file cannot be used, or None. A file that fails this is
    counted as unreadable: it is not what Claude Code writes."""
    if not isinstance(e, dict):
        return "not an object"
    sid = e.get("sessionId")
    if not isinstance(sid, str) or not _UUID.match(sid):
        return "no session id"
    pid = e.get("pid")
    if not isinstance(pid, int) or pid <= 1:        # also rejects True/False
        return "no pid"
    for k in _TEXT_FIELDS:
        if k in e and e[k] is not None:
            if not isinstance(e[k], str):
                return f"{k} is not text"
            # name and cwd reach the terminal: no escape sequences, no control codes
            if _CONTROL.search(e[k]):
                return f"{k} has control characters"
    return None


def live_session_files(entries, starts):
    """Session files whose process is still the one that wrote them, in the shape
    `claude agents --json` uses, plus the `configDir` the file was found in.

    `starts` is pid -> start time as `ps -o lstart` prints it under LC_ALL=C TZ=UTC,
    the same text Claude Code stores as procStart. A dead pid is a session that
    ended; a live pid with another start time is a reused pid - somebody else. A
    file with no start time cannot tell those apart, so it does not count.
    """
    out, seen = [], set()
    for e in entries or []:
        if entry_problem(e):
            continue
        pid, sid = e["pid"], e["sessionId"]
        if sid in seen or pid not in (starts or {}):
            continue
        # no start time never matches a real one: such a file cannot prove it
        # is still the same process, so it does not count
        if _norm(e.get("procStart")) != _norm(starts[pid]):
            continue
        seen.add(sid)
        row = {k: e[k] for k in ("pid", "sessionId", "cwd", "startedAt", "name",
                                 "status", "waitingFor", "configDir", "entrypoint")
               if e.get(k) is not None}
        if "status" in row:
            row["status"] = _STATUS.get(row["status"], row["status"])
        # who named it: only `user` makes it a role in the directory. Not a text
        # field: an odd value costs this field, not a session that is really there
        source = e.get("nameSource")
        if isinstance(source, str) and source and not _CONTROL.search(source):
            row["nameSource"] = source
        row["kind"] = _KIND.get(e.get("kind"), e.get("kind") or "interactive")
        if e.get("jobId"):
            row["id"] = e["jobId"]
        # the daemon's bookkeeping, kept so shown_sessions can leave it out
        if e.get("spare") is True:
            row["spare"] = True
        if isinstance(e.get("parkedJobId"), str) and e["parkedJobId"]:
            row["parkedJobId"] = e["parkedJobId"]
        out.append(row)
    return out


def parked_terminals(sessions):
    """hidden terminal's sessionId -> the sessionId of the row that answers for it.

    A terminal that parked its conversation as a job (ctrl+b) shows that job
    now; its own file stops at the status it had when it parked. It counts only
    while the job is a live session, whatever its status: after that, nothing
    else shows its window. The row that answers for it is the job - or, when
    that job was parked again, the first session along the chain that is
    shown: the job at its end, or a member of a loop of parked jobs, which
    keeps its own row. A spare has a job id too, and is not that job. The
    feed's fields are not checked one by one, so an id that is not text is
    nobody's job rather than a crash.
    """
    jobs = {s["id"]: s.get("sessionId") for s in sessions or []
            if isinstance(s.get("id"), str) and s["id"] and not s.get("spare")}
    shows = {s.get("sessionId"): jobs[s["parkedJobId"]] for s in sessions or []
             if not s.get("spare") and isinstance(s.get("parkedJobId"), str)
             and s["parkedJobId"] in jobs and s["parkedJobId"] != s.get("id")}
    # A job can be parked again (A -> J1 -> J2): follow to the one that is shown.
    # A loop has no end to show the window, so everyone on it keeps a row. Each
    # walk is bounded by the map's size - these files come from other processes.
    def on_a_loop(start):
        sid = start
        for _ in range(len(shows)):
            sid = shows.get(sid)
            if sid == start:
                return True
            if sid not in shows:
                return False
        return False
    hidden = {t for t in shows if not on_a_loop(t)}
    out = {}
    for t in hidden:
        # the first one along the way that is shown: the job at the end, or a
        # member of a loop that keeps its row
        sid = shows[t]
        for _ in range(len(shows)):
            if sid not in hidden:
                break
            sid = shows[sid]
        out[t] = sid
    return out


def shown_sessions(sessions):
    """The sessions that are rows: `claude agents --json` leaves out two kinds of
    session file, and so does this - a spare (`claude bg-spare`, a process the
    daemon starts ahead of the next background job, with no conversation), and
    a terminal that parked a job that is still a live session, unless it is on
    a loop of parked jobs (parked_terminals). Hidden is not closed: the row
    parked_terminals names answers for the terminal (its `parked`)."""
    hidden = parked_terminals(sessions)
    return [s for s in sessions or []
            if not s.get("spare") and s.get("sessionId") not in hidden]


def merge_sessions(agent_rows, file_rows):
    """The agents list, plus sessions only the files know about. A session in both
    keeps its agents row: that one is Claude Code's documented answer."""
    have = {r.get("sessionId") for r in agent_rows or []}
    # except who started it and who named it: the agents list does not say, and
    # a file does
    files = {r.get("sessionId"): r for r in file_rows or []}

    def filled(row):
        found = files.get(row.get("sessionId"), {})
        return dict(row, **{k: found[k] for k in ("entrypoint", "nameSource")
                            if found.get(k) and not row.get(k)})
    agents = [filled(r) for r in agent_rows or []]
    return agents + [r for r in file_rows or [] if r.get("sessionId") not in have]


def ps_rows(ps_output):
    """(pid, ppid, command) rows of `ps -eo pid,ppid,command`: pid as text,
    ppid as an int, in ps's order. A line without all three is skipped."""
    for line in (ps_output or "").splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) < 3 or not fields[1].isdigit():
            continue
        yield fields[0], int(fields[1]), fields[2]


def parse_ps_table(text):
    """pid -> (start, command) from `ps -axo pid=,lstart=,comm=` run under
    LC_ALL=C TZ=UTC. The start is five words ("Tue Sep 22 13:45:15 2026"),
    printed exactly as Claude Code stores a session's procStart."""
    out = {}
    for line in (text or "").splitlines():
        f = line.split()
        # a pid: ASCII digits, 1 or more ("²".isdigit() is True; the kernel's 0
        # is no process a kill takes) - what kill_plan's world check accepts
        if len(f) < 7 or not (f[0].isascii() and f[0].isdigit() and 0 < int(f[0]) < 10 ** 7):
            continue
        out[int(f[0])] = (" ".join(f[1:6]), " ".join(f[6:]))
    return out


def _is_claude(command):
    # `ps -o comm` is the executable's full path (spaces and all: the desktop app
    # ships Claude Code under ~/Library/Application Support), and a session that
    # retitles itself shows as `claude bg-spare` - so: last path part, first word
    base = (command.rsplit("/", 1)[-1].split() or [""])[0]
    # a daemon-run session executes the versioned binary itself (…/versions/2.1.280)
    return base == "claude" or (base.replace(".", "").isdigit() and base.count(".") == 2)


def claude_pids(table):
    """The pids running Claude Code, by binary name or versioned binary."""
    return sorted(pid for pid, (_start, cmd) in (table or {}).items() if _is_claude(cmd))


def claude_starts(table):
    """pid -> start time, for claude processes only. A pid and its start time are
    public; only a live claude process vouches for a session file."""
    return {pid: (table or {})[pid][0] for pid in claude_pids(table)}


# ------------------------------------------------------------- what agents run

def mark_of(env):
    """(harness, session id) that started a process, from its allowlisted env -
    plus, for Claude, the pid of the claude that started it when that is a number."""
    env = env or {}
    if env.get("CLAUDE_CODE_SESSION_ID"):
        pid = env.get("CLAUDE_PID", "")
        # a claude is never pid 0 or 1: what a process set there names no starter
        if pid.isascii() and pid.isdigit() and len(pid) < 8 and int(pid) > 1:
            return ("claude", env["CLAUDE_CODE_SESSION_ID"], int(pid))
        return ("claude", env["CLAUDE_CODE_SESSION_ID"])
    if env.get("CODEX_THREAD_ID"):
        return ("codex", env["CODEX_THREAD_ID"])
    return None


def parse_lsof_locks(text, lock_dir):
    """{thread id: holder pid} from `lsof -Fpn +D <lock_dir>`: the Codex threads
    whose lock file ($CODEX_HOME/thread-writer-locks/<thread id>.lock) a process
    holds open. The holder is the thread's host - the ChatGPT app, a VS Code
    window, the codex CLI (measured 2026-09-29: an idle thread keeps its lock,
    so this is "open", not "busy"). Another folder, another file, or a name that
    is no thread id is not a thread."""
    out, pid = {}, None
    for line in (text or "").splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            path = line[1:]
            folder, name = posixpath.split(path)   # text only: no file is read
            stem = name[:-len(".lock")] if name.endswith(".lock") else ""
            if folder == lock_dir.rstrip("/") and _UUID.fullmatch(stem):
                out.setdefault(stem, pid)
    return out


def parse_lsof_cwds(text):
    """{pid: its working folder} from `lsof -a -d cwd -Fpn`."""
    out, pid = {}, None
    for line in (text or "").splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            out[pid] = line[1:]
    return out


def parse_lsof_listen(text):
    """pid -> sorted listening TCP ports, from `lsof -nP -iTCP -sTCP:LISTEN -Fpn`."""
    out, pid = {}, None
    for line in (text or "").splitlines():
        if line.startswith("p") and line[1:].isascii() and line[1:].isdigit():
            pid = int(line[1:]) if 0 < int(line[1:]) < 10 ** 7 else None
        elif line.startswith("n") and pid is not None:
            port = line.rsplit(":", 1)[-1]
            # a listening socket has a port: 1..65535 (kill_plan's world shape)
            if port.isascii() and port.isdigit() and 0 < int(port) < 65536:
                out.setdefault(pid, set()).add(int(port))
    return {pid: sorted(ports) for pid, ports in out.items()}


def parse_lsof_established(text):
    """[(pid, local addr, local port, remote addr, remote port)] from `lsof -nP
    -iTCP -sTCP:ESTABLISHED -Fpn`; None when a connection line does not parse
    (a port shown as a name without -P): not read, never "none". Both ends of a
    connection on this machine appear; a client elsewhere only as the server's
    own socket."""
    out, pid = [], None
    for line in (text or "").splitlines():
        if line.startswith("p"):
            p = line[1:]
            pid = int(p) if p.isascii() and p.isdigit() and 0 < int(p) < 10 ** 7 else None
        elif line.startswith("n") and pid is not None and "->" in line:
            local, remote = line[1:].split("->", 1)
            (laddr, _, lport), (raddr, _, rport) = local.rpartition(":"), remote.rpartition(":")
            if not (all(x.isascii() and x.isdigit() and int(x) < 65536 for x in (lport, rport))
                    and laddr and raddr):
                return None
            out.append((pid, laddr.strip("[]"), int(lport), raddr.strip("[]"), int(rport)))
    return out


def _pid_text(text, low=1):
    # a pid as ps or lsof prints it: ASCII digits ("²".isdigit() is True), in range
    return int(text) if text.isascii() and text.isdigit() and low <= int(text) < 10 ** 7 else None


def parse_ps_world(text):
    """pid -> (ppid, start, command) from ONE `ps -axo pid=,ppid=,lstart=,command=`
    under LC_ALL=C TZ=UTC - parent, start and command from one snapshot (two ps
    runs can race). The start is five words, as parse_ps_table gives it. A line
    that is no row is left out: kill_plan's table check sees the hole."""
    out = {}
    for line in (text or "").splitlines():
        f = line.split()
        if len(f) < 8:
            continue
        pid, ppid = _pid_text(f[0], 0), _pid_text(f[1], 0)
        if pid is None or ppid is None:
            continue
        out[pid] = (ppid, " ".join(f[2:7]), " ".join(f[7:]))
    return out


def parse_netstat_unix(text):
    """The kernel's unix sockets from `netstat -f unix -n`: address -> Conn, the
    address of the socket it is connected to, "0" when that one closed. lsof
    can keep showing a closed peer's old address; this says it is gone."""
    out = {}
    for line in (text or "").splitlines():
        f = line.split()
        if len(f) >= 6 and all(c in "0123456789abcdef" for c in f[0]) and f[0]:
            out[f[0]] = f[5]
    return out


def parse_lsof_pipes(text, sockets=None):
    """pid -> {"stdio": peers, "other": peers} from `lsof -nP -F pftdn` for the
    whole machine. A pipe or socket end has its own address (d) and may name
    its peer's (n->); a FIFO is its path, and its holders are peers. Each side
    of a link is classed by ITS OWN fd: on fds 0-2 "stdio" - a break there can
    end the process; a pipe or FIFO on fds 3+ "other"; a unix socket on fds 3+
    is left out - it is how every process talks to a daemon, and how claude
    keeps the stdin of what it starts (killing that process does not end it).

    Not read - left out: a pid lsof did not list (another user's: lsof lists
    none), one whose fds it could not list (NOFD, or no numeric fd at all), and
    one with a counted end whose peer nobody listed - the link is there, to a
    process ccwho cannot see. An end whose peer closed is no link: a pipe then
    shows no name, a socket "->(none)" or a stale address that `sockets`
    (parse_netstat_unix: the kernel's own list) says is connected to nothing.
    Without `sockets`, a stale address counts as a peer nobody listed."""
    listed, fds, broken = {}, set(), set()
    holders, ends = {}, []
    pid = fd = typ = dev = None
    for line in (text or "").splitlines():
        tag, val = line[:1], line[1:]
        if tag == "p":
            pid, fd, typ, dev = _pid_text(val), None, None, None
            if pid is not None:
                listed.setdefault(pid, {"stdio": set(), "other": set()})
        elif pid is None:
            continue
        elif tag == "f":
            fd, typ, dev = val, None, None
            if val == "NOFD":
                broken.add(pid)
            elif val.isascii() and val.isdigit():
                fds.add(pid)
        elif tag == "t":
            typ = val
        elif tag == "d":
            dev = val
        elif tag == "n" and typ in ("PIPE", "unix") and dev:
            holders.setdefault(dev, []).append((pid, fd, typ))     # whatever its name shows
            if val.startswith("->") and len(val) > 2 and val != "->(none)":   # it names its peer
                ends.append((pid, fd, typ, val[2:], dev))
        elif tag == "n" and typ == "FIFO" and val:
            holders.setdefault("fifo:" + val, []).append((pid, fd, typ))
            ends.append((pid, fd, typ, "fifo:" + val, None))

    def side(fd, typ):
        stdio = fd in ("0", "1", "2")
        return None if typ == "unix" and not stdio else ("stdio" if stdio else "other")
    def hexnum(addr):
        try:
            return int(addr, 16)
        except (TypeError, ValueError):
            return None
    conn = None if sockets is None else {hexnum(a): hexnum(c) for a, c in sockets.items()}
    for pid, fd, typ, peer, dev in ends:
        held = holders.get(peer, [])
        if typ == "FIFO":               # its path names itself too: the peers are the others
            held = [h for h in held if h[0] != pid]
        if not held:
            closed = typ == "unix" and conn is not None and conn.get(hexnum(dev)) == 0
            if side(fd, typ) and not closed:
                broken.add(pid)         # a counted link to a process lsof did not list
            continue
        for hpid, hfd, htyp in held:
            if hpid == pid:
                continue                # a self-pipe: both ends its own
            if side(fd, typ):
                listed[pid][side(fd, typ)].add(hpid)
            if side(hfd, htyp):
                listed[hpid][side(hfd, htyp)].add(pid)
    return {p: v for p, v in listed.items() if p in fds and p not in broken}


def _plain_addr(addr):
    # a dual-stack socket shows an IPv4 peer as ::ffff:127.0.0.1
    return addr[7:] if addr.lower().startswith("::ffff:") and "." in addr else addr


def _loopback(addr):
    addr = _plain_addr(addr)
    return addr in ("::1", "localhost") or addr.startswith("127.")


# Secrets a command line can carry. Agents read ccwho's output, and a node process
# that renames itself can spill its whole environment into its command line. Each
# rule masks a VALUE and keeps what it belonged to, so the line still reads.
_QUOTED = r"""("[^"]*"|'[^']*'|\S+)"""
_SECRET_WORD = re.compile(r"(?i)token|key|secret|pass|auth|credential|cookie|session|pat")
_FLAG = re.compile(r"(?i)(--?(?:token|api[-_]?key|apikey|password|passwd|secret|auth|"
                   r"credentials?|key|pat)s?)(=|\s+)" + _QUOTED)
_ASSIGN = re.compile(r"(?<![\w\-?&/])([A-Za-z_][\w./:-]*)=" + _QUOTED)
_REDACT = (
    # one-letter password flags, only for the tools that mean it (ls -a is not)
    (re.compile(r"(\b(?:mysql|mysqldump|mariadb)\b(?:\s+\S+)*?\s-p)(\S+)"), r"\1***"),
    (re.compile(r"(\bredis-cli\b(?:\s+\S+)*?\s-a\s+)(\S+)"), r"\1***"),
    (re.compile(r"(\bsshpass\b(?:\s+\S+)*?\s-p\s+)(\S+)"), r"\1***"),
    (re.compile(r"(\s(?:-u|--user)\s+[^\s:]+:)(\S+)"), r"\1***"),
    (re.compile(r"(?i)((?:proxy-)?authorization\s*:\s*|x-api-key\s*:\s*|api-key\s*:\s*|"
                r"cookie\s*:\s*)([^'\"]+)"), r"\1***"),
    (re.compile(r"(?i)(bearer\s+)\S+"), r"\1***"),
    (re.compile(r"(\w+://)[^/\s@]+@"), r"\1***@"),
    (re.compile(r"(?i)([?&](?:access_token|api_key|apikey|key|token|secret|password|"
                r"auth)=)[^&\s'\"]+"), r"\1***"),
    (re.compile(r"(?i)(\"(?:token|apikey|api_key|secret|password|auth|access_token)\""
                r"\s*:\s*\")[^\"]*\""), r'\1***"'),
    (re.compile(r"\b(?:sk-[\w-]{8,}|sk_(?:live|test)_\w+|rk_(?:live|test)_\w+|"
                r"gh[pousr]_\w{8,}|github_pat_\w+|glpat-[\w-]{8,}|xox[a-z]-[\w-]+|"
                r"(?:AKIA|ASIA)[0-9A-Z]{12,}|AIza[\w-]{20,}|npm_\w{20,}|hf_\w{16,}|"
                r"eyJ[\w-]+\.eyJ[\w-]+\.[\w-]+)"), "***"),
)


def _mask_assign(m):
    # an environment-shaped KEY=value: every upper-case one (a spilled
    # environment), and any whose name says secret, whatever its case
    key = m.group(1)
    if key.isupper() or _SECRET_WORD.search(key):
        return f"{key}=***"
    return m.group(0)


def redact_command(cmd):
    """A command line safe to print: secret-looking values become `***`, and
    control characters `?` - any process can set its own title, and an escape
    sequence in it would otherwise retitle the window or repaint the list."""
    # line breaks and tabs are spacing, the rest of the control codes are not
    out = _CONTROL.sub("?", re.sub(r"[\t\n\r]", " ", cmd or ""))
    out = _FLAG.sub(r"\1\2***", out)
    for pattern, repl in _REDACT:
        out = pattern.sub(repl, out)
    return _ASSIGN.sub(_mask_assign, out)


# A session's helpers rather than its work: MCP servers, and the npm proxy some
# setups put in front of every npx. Hidden on a live row (an idle session keeps
# them alive); kept in Left behind (once the session is gone they are garbage).
# For display only - which sessions count as working is the engine's _INFRA.
# the program or package name of an MCP server, or the npm proxy - not any path
# that contains "mcp" or runs from the npx cache (a dev server can do both)
_HELPER = re.compile(r"(?:^|[\s/])(?:[\w.-]*-mcp(?:-server)?|mcp-server[\w.-]*|mcp_server"
                     r"[\w.-]*|safe-chain)(?:@\S*)?(?=\s|\Z)"
                     r"|@modelcontextprotocol/server-[\w.-]+"
                     # an installed MCP package, whatever file of it runs: not a
                     # project folder that is merely named *-mcp
                     r"|node_modules/(?:@[\w.-]+/)?[\w.-]*-mcp(?:-server)?/", re.I)
# what every claude runs as its own child to keep the Mac awake (measured
# 2026-09-27): a helper there, and work anywhere else (`caffeinate -i make`)
_KEEP_AWAKE = re.compile(r"^(?:/usr/bin/)?caffeinate -i -t \d+\Z")


def keeps_awake(cmd):
    """Is this the `caffeinate -i -t N` a claude runs as its own child? Only as
    the claude's child: under a command it is that command's work."""
    return bool(_KEEP_AWAKE.match(cmd or ""))


# the git daemon every claude runs to watch the project's files, and the shell it
# runs it in, which stops it when the claude ends (Claude Code's bash-edit-diff,
# measured 2026-12-30): `/bin/sh -c exec 3<&0; "$@" & watcher=$!; ... sh /x/git
# ... fsmonitor--daemon run`. A Bash command's shell is `zsh -c source ...`.
_WATCHES_FILES = re.compile(r"^(?:/bin/sh -c exec 3<&0; .* sh )?(?:/\S*/)?git (?:-.* )?"
                            r"fsmonitor--daemon run\Z", re.S)


def watches_files(cmd):
    """Is this the file watcher a claude runs as its own child, or a process of
    it? As keeps_awake: under a command it is that command's work."""
    return bool(_WATCHES_FILES.match(cmd or ""))


# an exited child nobody reaped yet: ps shows its name in brackets when it has
# only just exited, and `<defunct>` when it is left that way (macOS 27, review
# 5 of the stuck-reader slice). By text, not state (the table has none): a live
# process that named itself `(x)` is left out of its session's list - none did
# on the Mac measured 2026-09-27
_ZOMBIE = re.compile(r"^(?:\(.*\)|<defunct>)\Z")


# macOS runs python3 - Apple's, Homebrew's, python.org's - as .../Python.framework/
# .../Resources/Python.app/Contents/MacOS/Python: a script, not an app
_PY_FRAMEWORK = re.compile(r"^\S*/Python3?\.framework/\S*/Python\.app/Contents/MacOS/Python(?:\s|\Z)")


def _app_bundle(cmd):
    """The path of the app bundle the PROGRAM runs from, or None. `ps` shows a
    path with spaces unquoted (`/Applications/GIMP 2.app/...`), so the bundle is
    everything up to the first `.app/Contents/` - unless a word before it starts
    a flag or a new path: then the .app is an argument (`open -W /x/Foo.app`)."""
    cmd = cmd or ""
    at = cmd.find(".app/Contents/")
    if not cmd.startswith("/") or at < 0:
        return None
    head = cmd[:at]
    if any(w.startswith("/") or (w.startswith("-") and w != "-") for w in head.split()[1:]):
        return None
    return head


def _is_app(cmd):
    """The program is inside an app bundle - not merely a path among its
    arguments - and it is not the framework Python (a script runner)."""
    return _app_bundle(cmd) is not None and not _PY_FRAMEWORK.match(cmd or "")


_SCRIPT = re.compile(r"\s\S+\.[cm]?js(?:\s|\Z)")


def _node_mode(cmd):
    # an app's binary running a script (Electron as node): a CLI, not the app
    return _is_app(cmd) and bool(_SCRIPT.search(cmd or ""))


def _app_main(cmd):
    """An app's main executable: one bundle, run from its Contents/MacOS/, not
    as a script runner. A helper app nested in it, a CLI from its Resources or
    Developer folder, or its binary in node mode is none (builder review 4)."""
    head = _app_bundle(cmd)
    if head is None or not _is_app(cmd) or _node_mode(cmd):
        return False
    return cmd[len(head) + len(".app/Contents/"):].startswith("MacOS/")


def _app_name(cmd):
    """The app bundle's name, for a person: "Google Chrome"."""
    bundle = _app_bundle(cmd)
    return printable(bundle.rsplit("/", 1)[-1])[:40] if bundle else None


def program_name(cmd):
    """What a person calls it: the app ("Visual Studio Code" - a path with spaces
    has no first word that names it), else the program's short name."""
    # a node-mode CLI is no "Visual Studio Code"
    return (None if _node_mode(cmd) else _app_name(cmd)) or _name(cmd)


def _ancestors(table, pid):
    """The parents of `pid`, nearest first, up to (not including) launchd."""
    seen = {pid}
    while True:
        pid = (table or {}).get(pid, (0,))[0]
        if not isinstance(pid, int) or pid in seen or pid <= 1 or pid not in table:
            return
        seen.add(pid)
        yield pid



# a claude in a full `ps -o command` line (attribute's table), not in `comm`: the
# path can hold spaces (~/Library/Application Support), arguments follow
_CLAUDE_IN_COMMAND = re.compile(r"(?:^|/)(?:claude|\d+\.\d+\.\d+)(?:\s|\Z)")
# a terminal multiplexer server: what runs in it is the user's, whoever started it
# (ps shows the GNU screen server as SCREEN)
_MULTIPLEXER = re.compile(r"^(?:\S*/)?(?:tmux|screen|zellij)(?:\s|\Z)", re.I)


# per-user services a command starts on first use (`git commit -S`, `git push`
# with ControlPersist, the credential cache, jest's watchman, `colima start`,
# ollama): they inherit the agent's mark and then serve the whole login - its
# passphrases, keys, containers, models. The program itself, not a file that
# mentions one. Not ssh-agent: an agent's `eval $(ssh-agent)` is its own, and
# the login's agent is launchd's, which carries no mark
_SHARED_DAEMON = re.compile(
    r"^(?:\S*/)?(?:gpg-agent|dirmngr|scdaemon|keyboxd|watchman)(?:\s|\Z)"
    r"|^(?:\S*/)?git[ -]credential-cache--daemon(?:\s|\Z)"
    r"|^(?:\S*/)?(?:limactl hostagent|colima daemon)(?:\s|\Z)"
    r"|^(?:\S*/)?ollama serve(?:\s|\Z)"
    r"|^(?:\S*/)?adb\s.*fork-server|org\.gradle\.launcher\.daemon"
    r"|^(?:\S*/)?(?:gvproxy|vfkit|sccache)(?:\s|\Z)|^(?:\S*/)?qemu-system-\S+"
    r"|^(?:\S*/)?emacs\s(?:.*\s)?--(?:bg-|fg-)?daemon|^(?:\S*/)?mutagen daemon"
    r"|^ssh: .+ \[mux\]\Z")


# the transport of an ssh ControlMaster: its ProxyJump (`ssh -W host:port`) or
# ProxyCommand (`nc host port`, `cloudflared access ssh`). Measured: it is NOT
# the master's child but an orphan at ppid 1, so only its own shape tells.
# Killing it drops the master and every session on it
_SSH_JUMP = re.compile(r"^(?:\S*/)?ssh\s(?:.*\s)?-W\s*\S")
_SSH_PROXY = re.compile(r"^(?:\S*/)?cloudflared access ssh(?:\s|\Z)")
_NC = re.compile(r"^(?:\S*/)?nc\s")


def _ssh_transport(cmd):
    if _SSH_JUMP.search(cmd) or _SSH_PROXY.search(cmd):
        return True
    # nc connecting, not listening: `nc -l 3000` is a server an agent started
    return bool(_NC.search(cmd)) and not any(
        re.fullmatch(r"-\w*l\w*", t) for t in cmd.split()[1:])


def _unsure_why(table, pid, cmd, sessions_known, starter=None, over_claude=()):
    """Why a process whose session is not listed may still not be litter - or None.
    `left behind` is the group a clean-up agent kills: anything in doubt is not."""
    if not sessions_known:
        return "the session list is incomplete"
    if _SHARED_DAEMON.search(cmd):
        return "it is a shared user daemon"
    if _ssh_transport(cmd):
        return "it carries an ssh connection"
    parents = [table[a][2] for a in _ancestors(table, pid)]
    # what one runs is part of it: pinentry under gpg-agent, a model runner
    # under ollama, a port forward under a VM's host agent
    if any(_SHARED_DAEMON.search(c) for c in parents):
        return "it runs under a shared user daemon"
    # after /clear the claude runs on under a new session id; its work keeps the old
    if starter and starter in table and _is_a_claude(table[starter][2]):
        return "the claude that started it is still running"
    if _is_a_claude(cmd):
        return "it is a claude that ccwho does not list"
    # `caffeinate -i claude`, `script … claude`: killing it kills the claude under it
    if pid in over_claude:
        return f"a {over_claude[pid] if isinstance(over_claude, dict) else 'claude'} runs under it"
    if any(_is_a_claude(c) for c in parents):
        return "it runs under a claude that ccwho does not list"
    # the mark is inherited: in an app or tmux an agent opened, the user works on
    if _MULTIPLEXER.match(cmd) or any(_is_app(c) or _MULTIPLEXER.match(c)
                                      for c in parents):
        return "it runs in an app or tmux"
    return None


def attribute(table, marks, ports, sessions, sessions_known=True, own=None, named=None):
    """Who started what. `table` is pid -> (ppid, start, command), `marks` pid ->
    mark_of(...), `ports` pid -> [ports], `sessions` the live Claude sessions.

    Returns {"sessions": {sessionId: [proc]}, "left_behind": [proc], "codex": [proc],
    "unsure": [proc]}. A Claude mark naming a session that is not live is left
    behind - unless there is doubt (`unsure`, with `why`): the session list is
    incomplete (`sessions_known` False) or a running claude is an ancestor. An
    app is `unsure` in every group, whoever started it. A Codex mark is always its own group, because a Codex session's
    liveness is not known. A session's own process is not its work. A process
    with no mark is the nearest live session's when one runs above it (the tree:
    macOS hides a tool shell's environment), else nobody's; and neither is
    `own` (ccwho) or anything it runs.

    `named` is sessionId -> pids whose command line names that session, for
    processes whose environment could not be read: listed with the session, so
    the row's count and `ccwho ps` are the same processes.
    """
    live = {s.get("sessionId"): s.get("pid") for s in sessions or []}
    by_pid = {p: s for s, p in live.items() if p}
    # a live session is never anybody's work: a claude started from another
    # session's shell carries that session's mark, and listing it as work - or
    # as left behind - would hand a clean-up agent a live session to kill
    session_pids = {pid for pid in live.values() if pid}
    out = {"sessions": {sid: [] for sid in live}, "left_behind": [], "codex": [],
           "unsure": []}
    # every process with a running claude somewhere under it: one that looks
    # like claude, or a live session whatever its command (a dev build, a
    # symlink name) - killing the `script` above one hangs it up
    over_claude = {}
    for p, (_pp, _st, c) in (table or {}).items():
        kind = _agent_kind(c) or ("claude" if p in session_pids else None)
        for a in _ancestors(table, p) if kind else ():
            over_claude.setdefault(a, kind)
    marks = dict(marks or {})
    for sid, pids in (named or {}).items():
        if sid in live:
            for pid in pids:
                marks.setdefault(pid, ("claude", sid))
    # no mark - not read, or read with none - under a live session's claude:
    # the tree says whose it is, and the rules below say what it is (an agent
    # between them makes it "not sure"). A Bash tool shell is /bin/zsh, whose
    # environment macOS hides: without this no tool shell was ever listed
    tree = {}
    for pid, (_pp, _st, cmd) in (table or {}).items():
        if (isinstance(marks.get(pid), (tuple, list)) and len(marks[pid]) >= 2
                or _ZOMBIE.match(cmd or "")):
            continue
        owner = next((by_pid[a] for a in _ancestors(table, pid) if a in by_pid), None)
        if owner is not None:
            tree[pid] = owner
    for pid in sorted(set(marks) | set(tree)):
        # made up for the rules below, never listed as "marked": the signaller
        # compares that with the environment right before a signal
        mark = ("claude", tree[pid]) if pid in tree else marks[pid]
        if (not isinstance(mark, (tuple, list)) or len(mark) < 2
                or pid not in (table or {}) or pid in session_pids):
            continue
        if own and (pid == own or own in _ancestors(table, pid)):
            continue
        ppid, start, cmd = table[pid]
        harness, sid = mark[:2]
        # one rule: a process belongs to the NEAREST agent above it - a listed
        # live session, or any claude or Codex agent ccwho does not list (the
        # Agent SDK, `claude -p`, codex). The process tree outranks the mark:
        # an agent started from a session's shell passes its mark on
        nearest = None
        for a in _ancestors(table, pid):
            if a in by_pid or _is_an_agent(table[a][2]):
                nearest = a
                break
        marked = None if pid in tree else sid
        if harness == "claude" and nearest in by_pid:
            sid = by_pid[nearest]
        starter = mark[2] if len(mark) > 2 else None
        p = {"pid": pid, "ppid": ppid, "start": start, "command": safe_command(cmd),
             "command_full": redact_command(cmd),
             "ports": list((ports or {}).get(pid, [])), "orphan": ppid == 1,
             "helper": (is_helper(cmd) or (ppid in session_pids and keeps_awake(cmd))
                        or _own_watcher(table, pid, session_pids)),
             "harness": harness,
             "session": sid, "marked": marked}
        if _is_app(cmd):
            # an app an agent opened (measured: Docker Desktop, from Codex) is
            # the user's app now: never work to stop, never litter to clean
            out["unsure"].append(dict(p, why="it is an app"))
        elif _is_an_agent(cmd):
            out["unsure"].append(dict(p, why=f"it is a {_agent_kind(cmd)} that ccwho does not list"))
        elif nearest is not None and nearest not in by_pid:
            kind = _agent_kind(table[nearest][2])
            if harness == "codex" and kind == "Codex agent":
                out["codex"].append(p)      # Codex's own work: the codex line says it
            else:
                out["unsure"].append(dict(p, why=f"it runs under a {kind} that ccwho"
                                                 f" does not list"))
        elif harness == "codex":
            out["codex"].append(p)
        elif sid in live:
            out["sessions"][sid].append(p)
        elif why := _unsure_why(table, pid, cmd, sessions_known, starter, over_claude):
            out["unsure"].append(dict(p, why=why))
        else:
            out["left_behind"].append(p)
    return out


def _own_watcher(table, pid, session_pids):
    """Is `pid` in a file watcher that a claude itself runs - each process from
    it up to the claude is one of the watcher's?"""
    for p in [pid] + list(_ancestors(table, pid)):
        if p in session_pids:
            return p != pid
        if p not in table or not watches_files(table[p][2]):
            return False
    return False


def is_helper(command):
    return bool(_HELPER.search(command or ""))


# ------------------------------------------------ a wait loop that cannot end

# A background Bash task's output file. Absolute, with no `.` or `..` part: a
# relative one would be read against ccwho's own directory, not the loop's.
_TASK_OUTPUT = re.compile(r"^/(?:[^/\s]+/)*tasks/[\w-]+\.output\Z")
_UP = re.compile(r"(?:^|/)\.\.?(?:/|\Z)")
# the one loop shape that can be judged: a condition, and a body of one sleep
_LOOP = re.compile(r"\b(until|while)\s+(.+?);\s*do\s+sleep\s+(\S+?)\s*;\s*done\b", re.S)
# an assignment the shell makes as written: at the start of a command, and a
# value with nothing in it to expand - `echo F=/x` sets nothing, `F=/$D/x` sets
# something ccwho cannot see
_ASSIGN_PATH = re.compile(r"(?:^|(?<=[;&|\n]))\s*(?:export\s+)?([A-Za-z_]\w*)="
                          r"(/[^\s;'\"$`&|()<>]+)(?=[\s;&|]|\Z)")
_SECONDS = re.compile(r"^\d+(?:\.\d+)?\Z")
# the grep options that keep the question plain - "is this line in the file" -
# and so can be asked again by ccwho. -v, -L, -c, -z, -r and the rest ask
# something else, and a condition ccwho cannot re-ask is not judged
_GREP_PLAIN = set("qEFis")
# the last line Claude Code writes when a background task is over. Measured on
# 587 task files: 472 end in `exited with code N`, 24 in `killed`, the other 91
# in neither (still running, or never closed) - and those stay unknown
_TASK_END = re.compile(r"(?:^|\n)\[(?:exited with code -?\d+|killed)\]\s*\Z")


_VAR = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")
# escapes one grep knows and another does not (GNU's \d \s \w \b \| \+ ...):
# asked again by a different grep, the answer could differ
_UNPORTABLE_ESCAPE = re.compile(r"\\[A-Za-z0-9|+?<>{}`']")


def _expand(cond, names):
    """`cond` with each known $NAME replaced by its path, or None when anything
    else would be expanded by the shell - `$X`, `$'..'`, `$(..)`, backticks. The
    shell's value of those is not in the command line, and a pattern asked again
    without it asks a different question."""
    out, i, quote = [], 0, ""
    while i < len(cond):
        c = cond[i]
        if quote == "'":
            quote = "" if c == "'" else quote
        elif c == "\\":
            out.append(cond[i:i + 2])
            i += 2
            continue
        elif c in "'\"":
            quote = "" if quote == c else (quote or c)
        elif c == "`":
            return None
        elif c == "$":
            m = _VAR.match(cond, i)
            name = m and (m.group(1) or m.group(2))
            if name not in names:
                return None
            out.append(names[name])
            i = m.end()
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _grep(cond, names):
    """(grep argv without files, files) for a condition that is ONE plain grep
    and nothing else, or None."""
    cond = _expand(cond, names)
    if cond is None:
        return None
    try:
        lex = shlex.shlex(cond, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        words = list(lex)
    except ValueError:
        return None
    # a redirect of grep's noise is all that may follow it
    while len(words) >= 3 and words[-2] == ">" and words[-1] == "/dev/null":
        words = words[:-3] if words[-3] == "2" else words[:-2]
    # an operator, or a second command, is one more "file": it fails the check
    # that every file is a task output
    if words[:1] != ["grep"]:
        return None
    args, flags, pattern, files, i = words[1:], [], None, [], 0
    while i < len(args):
        w = args[i]
        if w.startswith("-") and len(w) > 1 and pattern is None:
            letters = w[1:]
            last_e = letters.endswith("e")
            if not set(letters.rstrip("e") if last_e else letters) <= _GREP_PLAIN \
                    or "e" in letters[:-1]:
                return None
            flags += ["-" + c for c in (letters[:-1] if last_e else letters)]
            if last_e:
                if i + 1 >= len(args):
                    return None
                pattern, i = args[i + 1], i + 2
                continue
        elif pattern is None:
            pattern = w
        else:
            files.append(w)
        i += 1
    if pattern is None or _UNPORTABLE_ESCAPE.search(pattern) \
            or ("-i" in flags and not pattern.isascii()):
        return None
    return flags + ["-e", pattern], files


def _names_before(cmd, at):
    """Variables set to a path before `at`, where set exactly once: the loop
    reads the value it had when it started, and two values is a guess."""
    seen = {}
    for m in _ASSIGN_PATH.finditer(cmd[:at]):
        seen.setdefault(m.group(1), []).append(m.group(2))
    return {k: v[0] for k, v in seen.items() if len(v) == 1}


_EVAL = re.compile(r"\beval\s+(?=')")


def _unwrap_eval(cmd):
    """The command inside the Bash tool's `eval '...'`, quoting undone - the
    grep ccwho asks again must get the pattern the loop's grep got."""
    m = _EVAL.search(cmd)
    if not m:
        return cmd
    try:
        lex = shlex.shlex(cmd[m.end():], posix=True)
        lex.whitespace_split = True
        return lex.get_token() or cmd
    except ValueError:
        return cmd


def wait_loop(cmd):
    """{"files", "sleep", "grep"} for a loop that waits on task outputs, else
    None. `grep` is the condition's own options and pattern, to ask it again.

    Only `until grep ... <task>.output; do sleep N; done`, or `while ! grep`:
    one grep on task outputs as the whole condition, one plain sleep as the whole
    body. Found 2026-09-24 - two such loops polled for a vitest summary that
    their test runs never printed, and kept their sessions `busy` for a day. Any
    other shape is not judged: the process a loop runs in is the Bash tool's
    shell, and it runs everything else in the command too.
    """
    if not cmd:
        return None
    cmd = _unwrap_eval(cmd)
    for m in _LOOP.finditer(cmd):
        kind, cond, secs = m.groups()
        # `done &`: the shell ccwho would signal is not the one looping
        after = cmd[m.end():].lstrip()
        if after.startswith("&") and not after.startswith("&&"):
            continue
        cond = cond.strip()
        if kind == "while":
            if not cond.startswith("! "):
                continue                # waits while the line IS there
            cond = cond[2:].strip()
        elif cond.startswith("!"):
            continue
        if not _SECONDS.match(secs):
            continue
        got = _grep(cond, _names_before(cmd, m.start()))
        if not got:
            continue
        argv, files = got
        if files and all(_TASK_OUTPUT.match(f) and not _UP.search(f) for f in files):
            return {"files": files, "sleep": float(secs), "grep": argv}
    return None


def cannot_end(files, grace):
    """Can a loop on these files never stop? `files` is one (tail, age seconds)
    per file it polls, or None where the file could not be read.

    Only when every file is finished and has stayed so for `grace` - longer than
    a loop sleeps, so it has had its look. Unknown is never "cannot end": the
    cost of a wrong yes is a live loop called dead.
    """
    if not files or any(f is None for f in files):
        return False
    return all(_TASK_END.search(tail or "") and age >= grace for tail, age in files)


# ------------------------------------------------ a reader that cannot end

# Programs that read standard input when the command gives them no file. `tr`
# never takes a file; the rest do, so each of their words must be a flag (a
# value on its own - `head -n 5` - looks like a file, and is not judged)
_ALWAYS_STDIN = {"tr"}
_STDIN_WITHOUT_FILES = {"cat", "cut", "head", "tail", "wc", "sort", "uniq"}


def stdin_reader(cmd):
    """Does `cmd` read its standard input - no file to read instead? Only the
    programs named above; anything else, or a line that does not split, is no."""
    try:
        words = shlex.split(cmd or "")
    except ValueError:
        return False
    if not words:
        return False
    program = words[0].rsplit("/", 1)[-1]
    if program in _ALWAYS_STDIN:
        return True
    return program in _STDIN_WITHOUT_FILES and all(w.startswith("-") for w in words[1:])


# `codex exec` reads its stdin to the end before it starts, when stdin is no
# terminal: as the prompt when none is given (or `-`), and since codex 0.118
# (2026-03-31) next to a prompt too, as a <stdin> block. Its subcommands read
# it only with `-`, so a subcommand is not judged. Its flags as of 0.154, top
# level and exec's: one that is not here may take a subcommand's place, so it
# is not judged either. A line codex itself rejects never lives to be judged.
_CODEX_VALUE_FLAGS = {"-c", "--config", "--enable", "--disable", "-m", "--model",
                      "--local-provider", "-p", "--profile", "-s", "--sandbox", "-C", "--cd",
                      "--add-dir", "--thread-source", "--output-schema", "--color", "-o",
                      "--output-last-message", "--remote", "--remote-auth-token-env", "-a",
                      "--ask-for-approval"}
_CODEX_LIST_FLAGS = {"-i", "--image"}           # values up to the next flag
_CODEX_BARE_FLAGS = {"--strict-config", "--oss", "--approve-for-me",
                     "--dangerously-bypass-approvals-and-sandbox",
                     "--dangerously-bypass-hook-trust", "--worktree", "--skip-git-repo-check",
                     "--ephemeral", "--ignore-user-config", "--ignore-rules", "--json",
                     "--search", "--no-alt-screen", "--yolo", "--experimental-json"}
_CODEX_EXEC_SUBCOMMANDS = {"resume", "fork", "review", "help"}


def codex_reads_stdin(cmd):
    """Does `cmd` run the codex executable as `codex exec` (or `e`) with no
    subcommand - the way that reads its stdin to the end before it starts?
    Not its npm wrapper (node running .../bin/codex): that waits on its child.
    ps shows no quotes, so a prompt whose first word is a subcommand's name
    is not judged."""
    toks = (cmd or "").split()
    if not toks:
        return False
    prog, used = _program(toks)
    if prog.rsplit("/", 1)[-1] != "codex":
        return False
    rest, i, verb = toks[used:], 0, None
    while i < len(rest):
        word = rest[i]
        i += 1
        if word == "--":
            return verb is not None             # the prompt follows
        if word.startswith("-") and word != "-":
            name = word.split("=", 1)[0]
            if name in _CODEX_VALUE_FLAGS:
                i += "=" not in word
            elif name in _CODEX_LIST_FLAGS:
                while "=" not in word and i < len(rest) and not rest[i].startswith("-"):
                    i += 1
            elif word not in _CODEX_BARE_FLAGS:
                return False                    # a flag ccwho does not know
        elif verb is None:
            if word not in ("exec", "e"):
                return False                    # the TUI, or another subcommand
            verb = word
        else:
            return word not in _CODEX_EXEC_SUBCOMMANDS     # the prompt's first word
    return verb is not None                     # no prompt: it is read from stdin


# the subcommands of codex (0.180) that draw no thread in their terminal
_CODEX_NO_TUI = {"exec", "e", "review", "login", "logout", "mcp", "plugin", "app-server",
                 "remote-control", "app", "completion", "update", "doctor", "sandbox", "debug",
                 "queue", "archive", "delete", "migrate-rollouts", "migrate-nfs-db",
                 "unarchive", "exec-server", "features", "help"}


def codex_tui(cmd):
    """Does `cmd` run the codex executable that draws a thread in its terminal?
    None: no. Else the thread it names, `codex resume <thread id>` - or "" when
    it names none: a new thread, the picker, a session's name, a fork (its new
    thread has another id). Not the npm wrapper: codex itself is its child, on
    the same terminal. An id in a prompt names nothing."""
    toks = (cmd or "").split()
    if not toks:
        return None
    prog, used = _program(toks)
    if prog.rsplit("/", 1)[-1] != "codex":
        return None
    rest, i, resume = toks[used:], 0, False
    while i < len(rest):
        word = rest[i]
        i += 1
        if word.startswith("-"):
            name = word.split("=", 1)[0]
            if name in _CODEX_VALUE_FLAGS:
                i += "=" not in word
            elif name in _CODEX_LIST_FLAGS:
                while "=" not in word and i < len(rest) and not rest[i].startswith("-"):
                    i += 1
        elif resume:
            return word.lower() if _UUID.fullmatch(word.lower()) else ""
        elif word in _CODEX_NO_TUI:
            return None
        elif word != "resume":
            return ""
        else:
            resume = True
    return ""


# what a thread is started again with, and only with a plain value: each goes into a
# shell line. Not what skips the approvals: that is asked for each time
_CODEX_KEPT = ("-m", "--model", "-p", "--profile", "-s", "--sandbox", "-a", "--ask-for-approval")
_CODEX_VALUE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/-]{0,63}\Z")


def codex_kept(opts):
    """Are these (off disk) options codex_opts gave?"""
    return (isinstance(opts, list) and len(opts) % 2 == 0 and all(isinstance(o, str) for o in opts)
            and all(n in _CODEX_KEPT and _CODEX_VALUE.match(v) for n, v in zip(opts[::2], opts[1::2])))


def codex_opts(cmd):
    """The options of this codex that its thread is to have again: [name, value, ...]."""
    if codex_tui(cmd) is None:
        return []
    toks, out, i, seen = cmd.split(), [], 0, 0
    rest = toks[_program(toks)[1]:]
    while i < len(rest):
        word = rest[i]
        i += 1
        if not word.startswith("-"):
            # "resume", then its thread; after these a prompt: words of it are no options
            if seen == 0 and word == "resume" or seen == 1 and _UUID.fullmatch(word):
                seen += 1
                continue
            break
        if word == "--":
            break
        name, eq, value = word.partition("=")
        if name in _CODEX_VALUE_FLAGS:
            if not eq:
                value, i = "".join(rest[i:i + 1]), i + 1
            if codex_kept([name, value]):
                out += [name, value]
        elif name in _CODEX_LIST_FLAGS and not eq:
            while i < len(rest) and not rest[i].startswith("-"):
                i += 1
    return out


def codex_shared(cmd):
    """Is `cmd` the server that all the codex of a terminal share? It lives on when they
    end, and holds their threads. Another app's serves that app alone."""
    toks = (cmd or "").split()
    return "app-server" in toks and any(w.startswith("unix://") or w == "--listen=unix://" for w in toks)


def codex_stays(cmd):
    """Does `cmd` run a codex that starts threads in the folder it was started
    in - `codex`, with a prompt or not? Not one sent to another folder (-C) or
    server (--remote), nor one that opens a thread that was there before
    (resume, fork, agents): that can be of any folder."""
    if codex_tui(cmd) is None:
        return False
    toks = cmd.split()
    rest, i = toks[_program(toks)[1]:], 0
    if any(w.startswith("-C") or w.split("=", 1)[0] in ("--cd", "--remote") for w in rest):
        return False            # before the prompt or after it
    while i < len(rest) and rest[i].startswith("-") and rest[i] != "--":
        name = rest[i].split("=", 1)[0]
        i += 1 + (name in _CODEX_VALUE_FLAGS and "=" not in rest[i])
    return rest[i:i + 1] not in (["resume"], ["fork"], ["agents"])


# what codex writes to stderr right before it reads its stdin (codex-rs
# exec/src/lib.rs); with a prompt, a codex before 0.118 never reads it, and says
# nothing of it
_CODEX_WAITS = {"Reading prompt from stdin...", "Reading additional input from stdin..."}


def codex_log_waits(fds, pid, tail):
    """Does `pid`'s stderr say codex waits for its stdin? fd 2 must be a file
    (parse_lsof_fds's answer names it) whose last line is the one codex writes
    right before it reads: a line after it says codex got past it. `tail(path)`
    is the file's end, or None. Not a file, or not read: None - unknown, never
    no."""
    _access, kind, name = ((fds or {}).get(pid) or {}).get("2", ("", "", ""))
    if kind != "REG" or not name.startswith("/"):
        return None
    text = tail(name)
    if text is None:
        return None
    return text.rstrip("\n").rsplit("\n", 1)[-1] in _CODEX_WAITS


# The Bash tool's own shell (measured 2026-09-27): the user's shell, sourcing
# Claude Code's snapshot of it before the command. Not an MCP server, a hook or
# the status line - claude's other children, whose stdin it does write to
_TOOL_SHELL = re.compile(r"^(?:\S*/)?(?:zsh|bash|sh)\s+-c\s+(?:-\w+\s+)*source\s+"
                         r"\S*/shell-snapshots/\S+")


def is_tool_shell(cmd):
    return bool(_TOOL_SHELL.match(cmd or ""))


def parse_lsof_unix(text):
    """`lsof -a -U -p PIDS -F pfdn`: pid -> {fd: (socket, "->peer" or a path)}.
    Nothing listed is {}; a line out of place is None - unknown, not "none"."""
    out, pid, fd = {}, None, None
    for line in (text or "").splitlines():
        tag, value = line[:1], line[1:]
        if tag == "p" and value.isdigit():
            pid, fd = int(value), None
            out.setdefault(pid, {})
        elif tag == "f" and pid is not None:
            fd = value
            out[pid][fd] = ("", "")
        elif tag in ("d", "n") and fd is not None:
            dev, name = out[pid][fd]
            out[pid][fd] = (value, name) if tag == "d" else (dev, value)
        else:
            return None
    return out


def stdin_from(unix, pid, claude):
    """Is `pid`'s fd 0 a socket whose other end `claude` holds? From
    parse_lsof_unix's answer; unknown is no."""
    peer = ((unix or {}).get(pid) or {}).get("0", ("", ""))[1]
    return peer.startswith("->") and any(
        dev == peer[2:] for dev, _name in ((unix or {}).get(claude) or {}).values())


# Any program can read its stdin: on 2026-10-07 a python3 read Claude Code's
# socket for 5.5 hours, and no command line says it would. What the kernel is
# doing says it: every thread blocked in read(), seen by `sample`, with fd 0
# the only fd such a read could be on.

_STACK_TOPS = "Sort by top of stack"
_STACK_TOP = re.compile(r"^\s+(\S+)\s+\(in ([^)]+)\)\s+(\d+)\s*$")
_THREAD = re.compile(r"^ {4}(\d+) Thread_")
_READ_TOPS = {("read", "libsystem_kernel.dylib"), ("__read_nocancel", "libsystem_kernel.dylib")}


def stack_reads(text):
    """Is every thread of a sampled process blocked in the kernel's read()?
    From `sample PID 1 10 -mayDie -file /dev/stdout`: its "Sort by top of
    stack" section, every entry of which must be that read - and must hold
    every sample of every thread (`    N Thread_..` in the call graph): the
    section leaves out a top seen fewer than 5 times, so a thread busy in many
    small functions shows nothing there (review 2). None when the report does
    not hold all that (sample failed, a thread left out): unknown, never "no"."""
    lines = (text or "").splitlines()
    at = next((i for i, line in enumerate(lines) if line.startswith(_STACK_TOPS)), None)
    if at is None:
        return None
    threads = sum(int(m.group(1)) for m in map(_THREAD.match, lines[:at]) if m)
    tops, counted = [], 0
    for line in lines[at + 1:]:
        if not line.strip():
            break
        m = _STACK_TOP.match(line)
        if not m:
            return None
        tops.append((m.group(1), m.group(2)))
        counted += int(m.group(3))
    if not tops or not threads or counted != threads:
        return None
    return all(t in _READ_TOPS for t in tops)


def parse_lsof_fds(text):
    """`lsof -nP -a -p PIDS -F pfatn`: pid -> {fd: (access, type, name)}.
    Nothing listed is {}; a line out of place is None - unknown, not "none"."""
    out, pid, fd = {}, None, None
    for line in (text or "").splitlines():
        tag, value = line[:1], line[1:]
        if tag == "p" and value.isdigit():
            pid, fd = int(value), None
            out.setdefault(pid, {})
        elif tag == "f" and pid is not None:
            fd = value
            out[pid][fd] = ("", "", "")
        elif tag in ("a", "t", "n") and fd is not None:
            access, kind, name = out[pid][fd]
            out[pid][fd] = {"a": (value, kind, name), "t": (access, value, name),
                            "n": (access, kind, value)}[tag]
        else:
            return None
    return out


# what a read never waits on for data: it returns, or it loops - and a loop
# uses CPU, which the sample's CPU check sees (stack_sample)
_NO_WAIT_KINDS = {"REG", "DIR"}
_ANSWERING_DEVICES = {"/dev/null", "/dev/zero", "/dev/random", "/dev/urandom"}


def only_stdin_can_block(fds, pid):
    """Is fd 0 the only fd of `pid` a read could wait on? fd 0 a socket open
    for reading (still the one proven: not moved to a FIFO or a tty); fds 1
    and 2 taken as output, written and not read; every other fd open for
    writing only, or a file, a folder or a device that always answers - zsh
    holds /dev/null on fd 10, bash its script on fd 255 (review 3). A pipe,
    a socket, a tty, a FIFO or anything else could be the read: Apple's lsof
    gives a pipe no access mode at all (review 1). cwd, txt and mem are a
    folder and files. From parse_lsof_fds's answer; unknown is no."""
    mine = (fds or {}).get(pid)
    access0, kind0, _name0 = mine.get("0", ("", "", "")) if mine else ("", "", "")
    if access0 not in ("r", "u") or kind0 != "unix":
        return False
    return all(fd in ("0", "1", "2") or access == "w"
               or kind in _NO_WAIT_KINDS or (kind == "CHR" and name in _ANSWERING_DEVICES)
               for fd, (access, kind, name) in mine.items())


def parse_cpu_time(text):
    """Seconds of CPU from `ps -o time=` ([[dd-]hh:]mm:ss.ss), or None."""
    words = (text or "").split()
    if len(words) != 1:
        return None
    days, _, clock = words[0].rpartition("-")
    parts = clock.split(":")
    try:
        if not 2 <= len(parts) <= 3 or (days and not days.isdigit()):
            return None
        secs = float(parts[-1]) + 60 * int(parts[-2]) + (3600 * int(parts[0]) if len(parts) == 3 else 0)
    except ValueError:
        return None
    return secs + 86400 * int(days or 0)


# a program's name as a row may print it: it comes from the process table,
# and goes to a terminal and to agents reading --json
_PROGRAM_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,31}")


def reader_name(cmd, comm=None):
    """The base name of a process's program - `ps -o comm` (on macOS its
    argv[0], spaces and all) when there is one, else the command's first word
    (ps prints no quotes) - or "a program" when that name is anything but a
    short plain word."""
    words = (cmd or "").split()
    name = (comm or (words[0] if words else "")).rsplit("/", 1)[-1]
    return name if _PROGRAM_NAME.fullmatch(name) else "a program"


def row_summary(mine):
    """What a live row says about its processes: work only, helpers left out."""
    work = [p for p in mine or [] if not p.get("helper")]
    return {"procs": len(work),
            "ports": sorted({port for p in work for port in p.get("ports", [])}),
            "detached": sum(1 for p in work if p.get("orphan"))}


# ------------------------------------------------ what ccwho prints of a command

# An allowlist, not a list of secrets: two reviews of redact_command each found
# secret shapes it missed, and a third found them in the allowlist's own "short
# plain word" - which is exactly what a short password looks like. So a value is
# printed only where its PLACE says it is harmless: a number, a file name, the
# value of a flag or key known to be harmless. Anything else becomes `…`.
# redact_command stays for `ccwho ps --full`.
_SECRET_PARTS = {"token", "tok", "secret", "password", "passwd", "pass", "pwd", "pw",
                 "auth", "authorization", "bearer", "basic", "credential",
                 "credentials", "cookie", "session", "sessionid", "sid", "key",
                 "apikey", "pat", "signature", "sig", "private", "jwt", "otp", "pin"}
_SECRET_WORDS = ("token", "secret", "pass", "apikey", "auth", "cred", "bearer", "cookie",
                 "session", "jwt")
# flags whose value is shown when it is a plain word: what a dev server listens on
# and how it runs
_SAFE_VALUE_FLAGS = {"--port", "--host", "--hostname", "--mode", "--env", "-m",
                     "--config", "--project", "--filter", "--workspace", "--target",
                     "--log-level", "--format", "--type", "--name"}
_SAFE_KEYS = {"PORT", "HOST", "HOSTNAME", "NODE_ENV", "ENV", "MODE", "CI", "TZ",
              "LANG", "LOG_LEVEL", "RAILS_ENV", "FLASK_ENV", "APP_ENV", "DEBUG",
              "PYTHONUNBUFFERED", "FORCE_COLOR", "NO_COLOR", "BROWSER", "VITE_PORT"}
# flags that take a password: after one, nothing more of the line is shown -
# a number included (redis-cli -a, openssl -k, ssh-keygen -N, plink -pw, curl -u,
# security -w)
_PASSWORD_FLAGS = {"-a", "-k", "-K", "-N", "-u", "-U", "-pw", "-w"}
# programs where -p or -P is a password rather than a port
_P_IS_PASSWORD = {"sshpass", "mysql", "mysqldump", "mariadb", "mysqladmin", "mongosh",
                  "mongo", "mongodump", "mongorestore", "sqlcmd", "zip", "unzip", "7z"}
# a password read from stdin: the words before it are the password
_STDIN_PASSWORD = {"--password-stdin", "--passwd-stdin", "--stdin"}
# programs whose arguments are data - piped into whatever reads a password
_DATA_PROGRAMS = {"echo", "printf", "yes"}
# a port, or a dotted number (an address, a version): never a long run of digits,
# which is what a PIN, a card or a token looks like
_NUMBER = re.compile(r"^(?:[0-9]{1,5}|[0-9]{1,3}(?:\.[0-9]{1,3}){1,3}(?::[0-9]{1,5})?)\Z")
_PLAIN = re.compile(r"^[A-Za-z][a-z._-]{0,15}\Z")         # letters only: `dev`, `Run`
# a file: a name with an extension code and config files use. A password or a
# signature can end in `.ab` or `.sig`; and capitals mixed with digits
# (`P4ssw0rd.js`) is a password's shape, not a file's (see _file)
_FILE = re.compile(r"^[A-Za-z0-9_][\w.-]{0,40}\.(?:js|mjs|cjs|ts|mts|cts|jsx|tsx|py|rb|go|"
                   r"rs|java|kt|swift|c|h|cc|cpp|sh|zsh|json|jsonl|yaml|yml|toml|md|txt|"
                   r"log|html|css|scss|sql|lock|conf|cfg|ini|xml|csv|vue|svelte|astro)\Z")
_PROGRAM = re.compile(r"^[A-Za-z0-9][\w.+-]{0,39}\Z")
_LONG_FLAG = re.compile(r"^(--[a-z][a-z0-9-]{1,30})(?:=(.*))?\Z", re.S)
_SHORT_FLAG = re.compile(r"^-([A-Za-z]{1,2}|[0-9]{1,3})\Z")     # -x, -pw, -5
# an npm package at a version: `chrome-devtools-mcp@latest`, `@scope/x@1.2.0`
# only at a tag: `welcome@123` and `summer@2024` are passwords as often as packages
_PACKAGE = re.compile(r"^(@[a-z][a-z-]{0,30}/)?[a-z][a-z-]{0,40}@(latest|next)\Z")
_ASSIGNMENT = re.compile(r"^([^=]{1,41})=(.*)\Z", re.S)
# a key that looks like an environment variable, or a plain lower-case name
_KEY = re.compile(r"^(?:[A-Z][A-Z0-9_]{0,40}|[a-z][a-z_]{0,20})\Z")
_VERSION = re.compile(r"^\(v?[0-9]{1,4}(\.[0-9]{1,4}){0,3}\)\Z")
_URL = re.compile(r"^[a-z][a-z0-9+.-]{1,10}://([^/?#]*)(.*)\Z", re.S)
_HOST = re.compile(r"^[a-z0-9.-]{1,40}(:[0-9]{1,5})?\Z")
_TOKEN_SHAPE = re.compile(r"sk-|sk_|rk_|gh[pousr]_|github_pat_|glpat-|xox[a-z]-|"
                          r"AKIA|ASIA|AIza|npm_|hf_|eyJ")


def _secret_name(name):
    lower = name.lower()
    parts = set(re.split(r"[-_./:]+", lower))
    parts |= {w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", name)}
    return bool(parts & _SECRET_PARTS) or any(w in lower for w in _SECRET_WORDS)


def _plain(word):
    """A short word of letters: `dev`, `http.server`. No digits - `hunter2`,
    `abcd1234` - and nothing long enough to be a key."""
    return bool(_PLAIN.match(word)) and not _secret_name(word)


def _file(word):
    stem = word.rsplit(".", 1)[0]
    mixed = any(c.isupper() for c in stem) and any(c.isdigit() for c in stem)
    return bool(_FILE.match(word)) and not mixed and not _TOKEN_SHAPE.search(word) \
        and not _secret_name(stem)


def _harmless_value(tok):
    """A flag's value that is safe whatever the flag: a package, a file (by its
    name). Or None. Not a number: after `-P` it is a PIN as often as a port, and
    the ports column already says which ports a process holds."""
    if _PACKAGE.match(tok):
        return tok
    base = tok.rstrip("/").rsplit("/", 1)[-1]
    return base if _file(base) else None


def _url(tok):
    m = _URL.match(tok)
    if not m:
        return None
    if "@" in tok:          # user:password@ - the password may hold a `/` or a `?`
        return f"{tok.split('://', 1)[0]}://…"
    host = m.group(1)
    if not _HOST.match(host):
        return "…"
    return f"{tok.split('://', 1)[0]}://{host}" + ("/…" if m.group(2) not in ("", "/") else "")


def _standalone(tok, subcommand):
    """A token that is not a flag's value: shown, or None. A plain word counts
    only in subcommand position (before the first flag): after flags, a word of
    letters is as likely a user name or a password as anything else."""
    if _NUMBER.match(tok) or _VERSION.match(tok) or _file(tok) or _PACKAGE.match(tok):
        return tok
    if subcommand and _plain(tok):
        return tok
    # a process title node sets, split across tokens: `(vitest 1)`, `(worker)` -
    # before any flag, where a title stands
    inner = tok.strip("()")
    if subcommand and inner != tok and (_NUMBER.match(inner) or _plain(inner)):
        return tok
    if (u := _url(tok)) is not None:
        return None if u == "…" else u
    if "/" in tok:
        base = tok.rstrip("/").rsplit("/", 1)[-1]
        if _file(base) or (subcommand and _plain(base)):
            return base
    return None


def _closes(tok):
    """A word after which nothing more of the line is shown: a secret-named word,
    or a header name (`Cookie:`) - what follows is its value, however many words."""
    return tok.endswith(":") or _secret_name(tok)


def safe_command(cmd, program=True):
    """The program and its harmless-looking arguments; `…` for the rest.

    Fails closed: after the first sign of a secret - a secret-named program, flag,
    key or word, a header name, a password flag - nothing more of the line is
    shown. program=False shapes text that has no program word (a Grep pattern).
    """
    if not isinstance(cmd, str):
        cmd = str(cmd) if isinstance(cmd, (int, float)) and not isinstance(cmd, bool) else ""
    text = re.sub(r"[\t\n\r]", " ", cmd)
    tokens = _CONTROL.sub("?", text).split()
    names = {t.rsplit("/", 1)[-1] for t in tokens}
    stdin_password = bool(names & _STDIN_PASSWORD) or ("sudo" in names and "-S" in tokens)
    out, program_seen, flag_seen, value_of = [], not program, False, None
    for i, tok in enumerate(tokens):
        shown, close = None, False
        flag, value_of = value_of, None
        if flag is not None and not tok.startswith("-"):   # this token is a flag's value
            if flag in _SAFE_VALUE_FLAGS:
                shown = _standalone(tok, True)
            else:
                shown = _harmless_value(tok)
            close = _closes(tok)
        elif (m := _ASSIGNMENT.match(tok)) and not tok.startswith("-") \
                and "/" not in m.group(1):
            key, value = m.groups()
            # a key of a sane shape, with a value: `JBSWY3DPEHPK3PXP=` is base32
            if not _KEY.match(key) or _TOKEN_SHAPE.search(key) or not value \
                    or value.startswith("=") or sum(c.isdigit() for c in key) > 2 \
                    or ("_" not in key and len(key) > 12):
                shown = None
            elif _secret_name(key):
                shown, close = f"{key}=…", True
            elif key.upper() in _SAFE_KEYS and (_NUMBER.match(value) or _plain(value)):
                shown = tok
            else:
                shown = f"{key}=…"
        elif not program_seen:
            name = tok.rsplit("/", 1)[-1].lstrip("-")       # `-zsh`: a login shell
            if _PROGRAM.match(name) and not _TOKEN_SHAPE.search(name):
                shown = name
                # sshpass, htpasswd - and echo or printf, whose arguments are data
                close = _secret_name(name) or stdin_password or name in _DATA_PROGRAMS
            program_seen = True
        elif m := _LONG_FLAG.match(tok):
            flag_seen = True
            name, value = m.groups()
            if _secret_name(name[2:]):
                shown, close = name if value is None else f"{name}=…", True
            elif value is None:
                shown, value_of = name, name
            elif name in _SAFE_VALUE_FLAGS:
                shown = f"{name}={value}" if _standalone(value, True) == value else f"{name}=…"
            else:
                shown = f"{name}=…"
        elif _SHORT_FLAG.match(tok):
            flag_seen = True
            shown, value_of = tok, tok
            if tok in _PASSWORD_FLAGS or (tok in ("-p", "-P") and names & _P_IS_PASSWORD):
                close = True
        elif tok.startswith("-"):
            # a flag of a shape ccwho does not parse (`--admin_code`, `-xyz`, `--`,
            # a look-alike letter): what it means is not known, so it ends the line
            shown, close = None, True
        else:
            shown = _standalone(tok, not flag_seen)
            close = _closes(tok)
        out.append(shown or "…")
        if close:
            if i + 1 < len(tokens):
                out.append("…")
            break
    collapsed = []
    for w in out:
        if not (w == "…" and collapsed and collapsed[-1] == "…"):
            collapsed.append(w)
    return " ".join(collapsed)


# ------------------------------------------------------------ what a kill takes

# every way Claude Code runs: the `claude` binary or its versioned copy
# (_CLAUDE_IN_COMMAND), and the npm package under node or npx
# An agent is known by the program that runs, never by a path among its
# arguments: `cd ~/src/codex && npm run dev` is no agent.
#  - an executable: claude, claude-code, claude.exe, .../claude/versions/N.N.N,
#    codex, or a file inside the agent's npm package (codex's vendor binary);
#  - a runtime (node, tsx, deno, bun) running the agent's script: the package's
#    cli.js, or .../bin/claude or .../bin/codex, anywhere among its arguments
#    (`node --require x.js .../cli.js` too);
#  - a package runner (npx, bunx; npm, pnpm, yarn with exec or dlx) running the
#    agent's package spec, after the flags and the values they take.
_RUNTIMES = {"node", "tsx", "ts-node", "deno", "bun"}
_PKG_RUNNERS = {"npx", "bunx", "npm", "pnpm", "yarn"}
_RUN_VERBS = {"exec", "dlx", "x"}
_RUNTIME_VALUE_FLAGS = {"-r", "--require", "--import", "--loader", "--experimental-loader",
                        "--max-old-space-size", "--inspect-port", "--conditions", "-C",
                        "--env-file", "--config"}
_VALUE_FLAGS = {"--prefix", "--cwd", "-C", "--filter", "-F", "-w", "--workspace", "--dir",
                "-p", "--package", "--registry", "--userconfig", "--cache"}
_CLAUDE_EXEC = re.compile(r"^claude(?:-code|\.exe)?\Z")
_CLAUDE_VERSION = re.compile(r"/claude/versions/\d+\.\d+\.\d+\Z")
_CLAUDE_PKG = re.compile(r"@anthropic-ai/(?:claude-code|claude-agent-sdk)(?:@[\w.^~-]+)?(?:/|\Z)")
_CODEX_PKG = re.compile(r"@openai/codex(?:@[\w.^~-]+)?(?:/|\Z)")
_AGENT_BIN = re.compile(r"/\.?bin/(claude|codex)\Z")


def _program(toks):
    """The executable, and how many words it takes: `ps` shows a path with
    spaces unquoted (~/Library/Application Support/...), so an absolute path
    goes on across words that start with a capital - `git clone https://...`
    stays git."""
    head = [toks[0]]
    if toks[0].startswith("/"):
        run = []
        for t in toks[1:8]:
            if not t[:1].isupper():
                break
            run.append(t)
        # `claude Fix the login bug` is a prompt, not a path with spaces
        while run and "/" not in " ".join(run):
            run.pop()
        while run and "/" not in run[-1] and not run[-1][:1].isupper():
            run.pop()
        head += run
    return " ".join(head), len(head)


def _kind_of_package(word):
    if _CLAUDE_PKG.search(word):
        return "claude"
    if _CODEX_PKG.search(word):
        return "Codex agent"
    return None


def _kind_of_script(word):
    m = _AGENT_BIN.search(word)
    if m:
        return "claude" if m.group(1) == "claude" else "Codex agent"
    return _kind_of_package(word)


def _agent_kind(cmd):
    """"claude" or "Codex agent" when the program that runs is one - else None."""
    toks = (cmd or "").split()
    if not toks:
        return None
    prog, used = _program(toks)
    base = prog.rsplit("/", 1)[-1]
    if _CLAUDE_EXEC.match(base) or _CLAUDE_VERSION.search(prog):
        return "claude"
    if base == "codex":
        return "Codex agent"
    if kind := _kind_of_package(prog):
        return kind
    rest = toks[used:]
    if base in _PKG_RUNNERS or (base == "bun" and rest[:1] == ["x"]):
        words, skip, verb_seen = [], None, base in ("npx", "bunx")
        for t in rest:
            if skip:
                # `-p`/`--package` names the package itself: `npx -p pkg cmd`
                if skip in ("-p", "--package") and (kind := _kind_of_package(t)):
                    return kind
                skip = None
            elif t in _VALUE_FLAGS:
                skip = t
            elif not t.startswith("-"):
                words.append(t)
        if not verb_seen:
            if not words or words[0] not in _RUN_VERBS:
                return None
            words = words[1:]
        return _kind_of_package(words[0]) if words else None
    if base in _RUNTIMES:
        skip = False
        for t in rest:
            if skip:
                skip = False
            elif t in _RUNTIME_VALUE_FLAGS:
                skip = True
            elif t.startswith("-") or t in ("run", "x"):
                continue
            else:
                return _kind_of_script(t)       # the script, and only it
    return None


def _is_an_agent(cmd):
    return _agent_kind(cmd) is not None


def _is_a_claude(cmd):
    return _agent_kind(cmd) == "claude"


def _doubt(table, pid, cmd, below=None):
    """Why a process is not litter by its own shape, whatever its session: a
    shared daemon, an ssh connection, what a daemon runs, an app, tmux - or
    None. A LIVE session's work gets no other doubt from attribute().

    `below`: the session's own claude. Only what is between it and the process
    counts: the terminal app above every claude is no reason to doubt its work."""
    if _SHARED_DAEMON.search(cmd):
        return "it is a shared user daemon"
    if _ssh_transport(cmd):
        return "it carries an ssh connection"
    if _is_app(cmd):
        return "it is an app"
    parents = []
    for a in _ancestors(table, pid):
        if a == below:
            break
        parents.append(table[a][2])
    if any(_SHARED_DAEMON.search(c) for c in parents):
        return "it runs under a shared user daemon"
    if _MULTIPLEXER.match(cmd) or any(_is_app(c) or _MULTIPLEXER.match(c)
                                      for c in parents):
        return "it runs in an app or tmux"
    return None


_SHELLS = {"bash", "zsh", "fish", "sh", "dash", "ksh", "mksh", "tcsh", "csh", "nu", "xonsh",
           "pwsh", "elvish", "yash", "osh", "ash", "rbash"}


def is_shell(name):
    """Is this the name of a shell? A login shell's begins with "-"."""
    return name.removeprefix("-").rsplit("/", 1)[-1] in _SHELLS


_SHELL_VALUE_OPTS = {"--rcfile", "--init-file", "-o", "+o", "-O", "+O", "--emulate"}
# a program that serves a person a terminal, a notebook or an editor: whatever
# runs under it may be theirs, shell or not
_SESSION_HOSTS = {"dtach", "abduco", "ttyd", "gotty", "mosh-server", "sshd", "code-server",
                  "code-tunnel", "jupyter", "jupyter-lab", "jupyter-notebook", "jupyter-server"}


_HOST_MODULES = {"jupyter", "jupyterlab", "notebook", "jupyter_server", "nbclassic"}
_INTERPRETERS = re.compile(r"^(?:python[\d.]*|Python|node|tsx|deno|bun)\Z")


def _session_host(cmd):
    """A program that serves a person - by its program word, or, when an
    interpreter runs it (jupyter-lab and code-server are scripts; ps shows the
    interpreter first), by its script or `-m` module."""
    toks = (cmd or "").split()
    if not toks:
        return False
    prog, used = _program(toks)
    base = prog.rsplit("/", 1)[-1]
    if base.startswith(("sshd", "sshd-session")) or toks[0].startswith(("sshd:", "sshd-session:")):
        return True
    if base in _SESSION_HOSTS or (base == "code" and toks[used:used + 1] == ["tunnel"]):
        return True
    if _INTERPRETERS.match(base):
        rest = toks[used:]
        if "-m" in rest[:-1]:
            return rest[rest.index("-m") + 1].split(".")[0] in _HOST_MODULES
        script = next((t for t in rest if not t.startswith("-")), "")
        return script.rsplit("/", 1)[-1] in _SESSION_HOSTS or "/code-server/" in script
    return False


def _person_shell(cmd):
    """A shell someone may be typing in: a login shell (`-zsh`), or one run
    with only options - no script, no `-c`. Only its LEADING options count: a
    tool shell's eval text (`grep -i`, `sed -i`) is not its options."""
    toks = (cmd or "").split()
    if not toks:
        return False
    if toks[0].startswith("-") and toks[0][1:].rsplit("/", 1)[-1] in _SHELLS:
        return True
    if toks[0].rsplit("/", 1)[-1] not in _SHELLS:
        return False
    args, k = toks[1:], 0
    if toks[0].rsplit("/", 1)[-1] == "fish" and ("-C" in args or "--init-command" in args):
        return True                     # fish's init command, then the prompt
    while k < len(args):
        a = args[k]
        if a in _SHELL_VALUE_OPTS:
            k += 2
        elif a.startswith("--"):
            k += 1                      # --norc, --login: `c` in a long option is no -c
        elif a[:1] in "-+" and len(a) > 1:
            if "c" in a[1:]:
                return False            # a command: a tool call
            if "i" in a[1:]:
                return True
            k += 1
        else:
            return False                # a script
    return True


# refusal only: an agent's package or binary anywhere in a member's command. A
# false positive costs a refusal; a miss would cost an agent
_ANY_AGENT = re.compile(r"@anthropic-ai/(?:claude-code|claude-agent-sdk)|@openai/codex"
                        r"|/claude-code/|/claude/versions/|/\.?bin/(?:claude|codex)(?:\s|\Z)")


def _name(cmd):
    return (safe_command(cmd).split() or ["?"])[0]


_PID_LIMIT = 10 ** 7
_ATT_GROUPS = ("left_behind", "codex", "unsure")
_WORLD_PARTS = {"table", "att", "sessions", "own", "ports", "pipes", "marks", "connections", "mine"}


def _number(v, low, high):
    # exact types: a subclass can override hashing, comparing, splitting
    return type(v) is int and low <= v < high


def _a(kind):
    # "a claude", "a Codex agent" - and "an agent" as it is
    return kind if kind.startswith("an ") else f"a {kind}"


def world_problem(world):
    """What in `world` is not in the shape kill_plan's docstring gives it, or
    None. The world is built by ccwho's own reader: a part out of shape is a
    ccwho bug, and the whole plan refuses (owner's choice, 2026-09-26). The
    "not read" forms are shapes too: None for ports, pipes, marks or
    connections; a pid left out of marks or pipes. A session without a pid is
    read: a session with no process."""
    def pid(v, low=1):
        return _number(v, low, _PID_LIMIT)

    def pids(v):
        return type(v) in (set, frozenset, list, tuple) and all(pid(x) for x in v)

    def text(v):
        return v is None or type(v) is str

    def seq(v):
        return type(v) in (list, tuple)
    if type(world) is not dict:
        return "the world is no map"
    if set(world) - _WORLD_PARTS:
        return "an unknown part"
    for part in ("table", "att", "sessions", "own"):
        if part not in world:
            return f"no {part}"
    table = world["table"]
    if type(table) is not dict or not all(
            pid(k, 0) and seq(v) and len(v) == 3 and pid(v[0], 0)
            and type(v[1]) is str and type(v[2]) is str for k, v in table.items()):
        return "table"
    # no loop: the kernel and launchd have parent 0, and every chain of
    # parents ends at 0 or at a pid with no row (a parent that exited)
    if any(table[k][0] != 0 for k in (0, 1) if k in table):
        return "table: the kernel or launchd has a parent"
    done = set()
    for k in table:
        chain, q = set(), k
        while q in table and q not in done and q not in chain and q != 0:
            chain.add(q)
            q = table[q][0]
        if q in chain:
            return "table: a loop of parents"
        done |= chain
    if not pid(world["own"], 2):          # ccwho is never the kernel or launchd
        return "own"
    sessions = world["sessions"]
    if type(sessions) is not list or not all(
            type(x) is dict and (x.get("pid") is None or pid(x["pid"]))
            and text(x.get("sessionId")) for x in sessions):
        return "sessions"
    att = world["att"]
    if type(att) is not dict or set(att) - {"sessions", *_ATT_GROUPS}:
        return "att"
    lists = [att.get(g, []) for g in _ATT_GROUPS]      # a part left out: none
    if type(att.get("sessions", {})) is not dict:
        return "att sessions"
    for sid, work in att.get("sessions", {}).items():
        if type(sid) is not str:
            return "att sessions"
        lists.append(work)
    seen = []
    for entries in lists:
        if not seq(entries) or not all(
                type(e) is dict and pid(e.get("pid"))
                and all(text(e.get(f)) for f in ("why", "session", "marked", "harness"))
                for e in entries) or (entries is att.get("unsure") and not all(
                    type(e.get("why")) is str for e in entries)):       # unsure says why
            return "att entries"
        seen += [e["pid"] for e in entries]
    if len(seen) != len(set(seen)):
        return "att: a pid in two groups"
    ports = world.get("ports")
    if ports is not None and (type(ports) is not dict or not all(
            pid(k) and seq(v) and all(_number(x, 1, 65536) for x in v)
            for k, v in ports.items())):
        return "ports"
    pipes = world.get("pipes")
    if pipes is not None and (type(pipes) is not dict or not all(
            pid(k) and (pids(v) or (type(v) is dict and set(v) <= {"in", "out", "stdio", "other"}
                                    and all(pids(x) for x in v.values())))
            for k, v in pipes.items())):
        return "pipes"
    marks = world.get("marks")
    if marks is not None and (type(marks) is not dict or not all(
            pid(k) and (v is None or (seq(v) and len(v) in (2, 3)
                                      and type(v[0]) is str and type(v[1]) is str
                                      and (len(v) == 2 or v[2] is None or pid(v[2]))))
            for k, v in marks.items())):
        return "marks"
    conns = world.get("connections")
    if conns is not None and (not seq(conns) or not all(
            seq(c) and len(c) == 5 and pid(c[0])
            and type(c[1]) is str and c[1] and _number(c[2], 0, 65536)
            and type(c[3]) is str and c[3] and _number(c[4], 0, 65536) for c in conns)):
        return "connections"
    if not text(world.get("mine")):
        return "mine"
    return None


def _shown_line(text):
    # control characters, and the format ones that reorder or break what a
    # person reads (bidi overrides, U+2028): a question mark each
    return "".join("?" if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") else c
                   for c in text)


# kill_plan's answer when a session started nothing that still runs: the one
# empty plan that is known, not "not known" (ccwho stop tells them apart)
SESSION_LEFT_NOTHING = "that session left nothing running"


def kill_plan(mode, target, world):
    # every result leaves through here, one line per text: printable() keeps
    # \t and \n for recaps, and a session id is whatever a process set
    problem = world_problem(world)
    plan = (_kill_plan(mode, target, world) if problem is None else
            {"kill": [], "spare": [], "why": f"the world ccwho read is not in its shape ({problem})"
                                             f" - nothing killed; this is a ccwho bug"})

    def line(entry):
        return {k: _shown_line(v) if isinstance(v, str) else v for k, v in entry.items()}
    return dict(line({k: v for k, v in plan.items() if k not in ("kill", "spare")}),
                kill=[line(e) for e in plan["kill"]], spare=[line(e) for e in plan["spare"]])


def _kill_plan(mode, target, world):
    """What a kill would signal - from one scan, before anything is signalled.

    A person at a terminal decides (the owner's model, 2026-09-25): the plan
    lists every process the kill takes, each with a "note" that says what
    ccwho doubts about it - an app, a shared daemon, a shell, a client on its
    port, a pipe to a live process, no agent started it. A note never refuses:
    the caller shows the list and the person confirms.

    Returns {"kill": [proc], "spare": [proc with "why"]} and, when it takes
    nothing for one reason, "why". A proc has pid, ppid, start, command (short
    form), ports, harness, session, "marked" (the mark the signaller checks
    again) and, when killed, "root": the top of the tree it is taken with.

    mode "pid": `target` {"pid", "start"} as listed. The pid and everything
        under it: SIGTERM to a `zsh -c` tool shell is not passed on.
    mode "port": every holder of the port. A holder under an orphan left behind
        is taken with the orphan's tree, any other with its own.
    mode "clean": every orphan left behind, with its tree. What ccwho is not
        sure was left behind (unsure, Codex, not an orphan) is spared, by name.
    mode "mine": `target` is the caller's session id: what that session
        started. For an agent only: world["mine"] must be the same id.
    mode "session": not built.

    Hard guards, for everyone. They refuse, and one member refused spares its
    whole tree: a live Claude session; an agent (every claude and codex form)
    or a process with one under it; ccwho, the shell chain that runs it, and
    what it runs; a pid gone, reused, or without a start time to check again;
    a parent with no row above an agent, ccwho or a marked process (a parent
    that exited while ps ran: run it again); the kernel or launchd (pid 0 or
    1), as a root or a member; a world not in its shape (world_problem: a
    ccwho bug - the whole plan refuses).
    Also a member linked by a pipe to an agent, to this ccwho run, or to
    a process with an agent under it (up to the nearest app or multiplexer:
    an IDE hosting claude is a note) - through other processes: a process
    ends through a link only on its OWN counted end - a pipe or FIFO on any
    fd, a socket on its fds 0-2; an agent's or ccwho's end counts only on its
    own fd 0-2, and so does an app's main executable (Contents/MacOS, not a
    helper, a bundled CLI or node mode) (owner's choices, 2026-09-26) - and a
    member carrying another
    session's mark than the tree's top (an agent no name list knows runs there).

    An agent runs ccwho: world["mine"] is its own session id, from its own
    environment. It takes only a tree whose top its session started and never
    its session's helpers;
    `clean` is other sessions' litter, and without the environments read
    nothing is known to be its own. "Its session started" means the mark its
    environment carried, as read - never a command line that names the
    session. No person reads its notes, so any note on a tree refuses it: an
    agent takes only what ccwho has no doubt about.

    `world`: "table" pid -> (ppid, start, command), "att" (attribute's answer
    for the same scan: a map of lists of entries with a pid; not read - a
    list or entry not in that shape - refuses), "sessions" [{"pid",
    "sessionId"}] (the live ones; out of shape - not a list, or a pid that is
    no whole pid - refuses: the live-session guard would be blind), "own"
    (ccwho's pid), "ports" pid ->
    [ports], "pipes" pid -> the pids holding the other end of any pipe it
    holds, at any fd (stdio, `>(...)`, /dev/fd/N, a child's pipe), read at
    kill time - a set, a list or a tuple of pids (fds not known), or a map:
    "in", "out", "stdio" (peers on its own fds 0-2) and "other" (peers through
    a pipe or FIFO on its fds 3+; a unix socket there is left out - it is how
    every process talks to a daemon). A socketpair on fds 0-2 counts as a pipe.
    A pid lsof did not list is left out (not read), never given an empty entry.
    "marks" pid -> mark_of(...) (None: read, no mark).
    "marked" is shown one line (60 characters): the signaller takes only a pid
    whose fresh plan lists the same "marked", and right before the signal
    compares the id in its environment whole with the fresh world's mark.
    "connections" [(pid, laddr, lport, raddr, rport)], "mine" (text). Every
    pid an int, every text a str. The "not read" forms: None for ports,
    pipes, marks or connections, a pid left out of marks or pipes - a note,
    or for an agent, a refusal. A session without a pid is
    a session with no process (a queued background job): no pid to guard.
    Anything else out of shape refuses the whole plan.
    """
    # world_problem() read the world whole before this: every part here is in
    # its shape, and None or a pid left out means "not read"
    def whole(v):
        # the target only - it comes from the command line or JSON: a pid, or
        # a pid as text in ASCII digits ("²".isdigit() is True), or an
        # integral float; never a bool
        if isinstance(v, str):
            v = v.strip()
            v = int(v) if v.isascii() and v.isdigit() and len(v) < 8 else None
        elif isinstance(v, float):
            v = int(v) if v.is_integer() and abs(v) < _PID_LIMIT else None
        elif not isinstance(v, int) or isinstance(v, bool):
            v = None
        return v if v is not None and 1 <= v < _PID_LIMIT else None
    table = {k: tuple(v) for k, v in world["table"].items()}
    att = {name: list(world["att"].get(name) or ()) for name in ("left_behind", "codex", "unsure")}
    att["sessions"] = {sid: list(work) for sid, work in (world["att"].get("sessions") or {}).items()}
    ports_read = world.get("ports") is not None
    ports = {k: list(v) for k, v in (world.get("ports") or {}).items()}
    own = world["own"]
    # pipes: `linked` is every edge both ways. A process ends through a link
    # only on its OWN counted end (a pipe or FIFO on any fd, a socket on its
    # fds 0-2); an agent or ccwho itself only on its own fds 0-2 (owner's
    # choices, 2026-09-26). `pipes_read`: the pids whose own pipes were read;
    # one left out was not - then every link counts
    raw_pipes = world.get("pipes")
    # stdio_of[p]: the peers on p's own fds 0-2 ("in", "out", "stdio"; a plain
    # set is not known, so it is stdio). An agent or ccwho ends only when a
    # link on its OWN stdio breaks (owner's choice, after the builder spike):
    # every process an agent starts holds a socketpair whose other end claude
    # keeps on its fd 3+, and killing that process does not end claude
    pipes_read, linked, stdio_of, own_of = set(raw_pipes or ()), {}, {}, {}
    for k, v in (raw_pipes or {}).items():
        parts = list(v.values()) if isinstance(v, dict) else [v]
        stdio_of[k] = ({x for key in ("in", "out", "stdio") for x in v.get(key, ())}
                       if isinstance(v, dict) else set(v))
        own_of[k] = {x for part in parts for x in part}
        for x in (x for part in parts for x in part):
            linked.setdefault(k, set()).add(x)
            linked.setdefault(x, set()).add(k)
    # a plain set says no fd: its link counts as stdio on BOTH sides
    for k, v in (raw_pipes or {}).items():
        if not isinstance(v, dict):
            for x in v:
                stdio_of.setdefault(x, set()).add(k)
                own_of.setdefault(x, set()).add(k)
    marks_read = world.get("marks") is not None
    marks = {k: tuple(v) if v else None for k, v in (world.get("marks") or {}).items()}
    conns = world.get("connections")
    conns = None if conns is None else [tuple(c) for c in conns]
    sessions = [{"pid": s.get("pid"), "sessionId": s.get("sessionId")} for s in world["sessions"]]
    live = {s["pid"] for s in sessions if s["pid"]}
    agent = world.get("mine") is not None
    mine = world.get("mine") if world.get("mine") and _UUID.match(world["mine"]) else None
    group = {}
    for sid, work in att["sessions"].items():
        for p in work:
            group[p["pid"]] = ("session", sid, p)
    for name in ("left_behind", "codex", "unsure"):
        for p in att[name]:
            group[p["pid"]] = (name, p.get("session"), p)
    above_ccwho = set(_ancestors(table, own)) if own in table else set()
    # an ancestor of any agent, or of a live session whatever its command:
    # killing it ends or hangs up what runs under it
    over_agent = {}
    for q, (_pp, _st, c) in table.items():
        kind = (_agent_kind(c) or ("claude" if q in live else None)
                or ("an agent" if _ANY_AGENT.search(c) else None))
        for a in _ancestors(table, q) if kind else ():
            over_agent.setdefault(a, kind)
    session_pid = {s["sessionId"]: s["pid"] for s in sessions if s.get("sessionId")}
    codex_note = "ccwho cannot tell whether the Codex session that started it is still running"
    chosen = None           # mode "mine" or "session": the session whose work it is

    def nothing(why, unread=False):
        # unread: a source could not be read - the caller could not tell (exit 4)
        return {"kill": [], "spare": [], "why": why, "unread": unread}

    def cmd_of(pid):
        return table.get(pid, (0, "", ""))[2]

    def shown(v):
        return printable(v)[:60] if isinstance(v, str) else None

    def env_mark(pid):
        # the mark its environment carried, as read: never a guess from a command line
        # marks not read: nothing is known - attribute's list may hold a guess
        mark = marks.get(pid)
        return mark[:2] if mark else None

    def proc(pid):
        _ppid, start, cmd = table.get(pid, (0, "", ""))
        kind, mark = group.get(pid), env_mark(pid)
        return {"pid": pid, "ppid": _ppid, "start": printable(start), "command": safe_command(cmd),
                "ports": list(ports.get(pid) or []),
                "harness": shown(mark[0] if mark else kind[2].get("harness") if kind else None),
                "session": shown(kind[1] if kind else mark[1] if mark else None),
                # the mark in its environment: what the signaller checks again
                "marked": shown(mark[1]) if mark else None}

    def spare(pid, why):
        return dict(proc(pid), why=why)

    def untouchable(pid):
        """A hard guard: why nobody may kill `pid`, or None."""
        if pid <= 1:                    # the kernel, launchd: kill(0) is our own group
            return f"{pid} is no process ccwho would kill"
        if pid in live:
            return f"{pid} is a live Claude session - ccwho does not kill a session"
        if pid in above_ccwho:
            return f"{pid} runs ccwho - killing it would end this command"
        if pid in ccwho_chain:
            return f"{pid} is part of this ccwho run"
        kind = _agent_kind(cmd_of(pid))
        if kind:
            return f"{pid} looks like a {kind} - ccwho does not kill an agent"
        if _ANY_AGENT.search(cmd_of(pid)):
            return f"{pid} may be an agent - its command names one"
        if pid in over_agent:
            return f"{_a(over_agent[pid])} runs under {pid} - killing it would end it"
        if not table.get(pid, (0, ""))[1].strip():
            return f"cannot prove {pid} is the same process"
        return None

    def mark_sid(pid):
        mark = env_mark(pid)
        return mark[1] if mark else None

    def is_mine(pid):
        # its environment carries the agent's own session id (an agent's plan
        # without the environments read has stopped before this)
        return mark_sid(pid) == mine

    own_chain = ({own} | above_ccwho) if own in table else set()

    children = {}
    for q, row in table.items():
        children.setdefault(row[0], []).append(q)

    def subtree(root):
        out, todo, seen = [], [root], set()
        while todo:
            q = todo.pop(0)
            if q in seen:
                continue
            seen.add(q)
            out.append(q)
            todo += sorted(children.get(q, []))
        return out

    ccwho_chain = own_chain | (set(subtree(own)) if own in table else set())
    # what a pipe links to an agent or to this ccwho run, at any distance:
    # walked once, from each of them. linked_to[q] = (the next pid on the
    # way, the agent or ccwho process at the end)
    agents = live | {q for q in table if _agent_kind(cmd_of(q)) or _ANY_AGENT.search(cmd_of(q))}
    # what runs an agent (`script ... claude`, a pty wrapper) or ccwho ends it
    # too - up to the nearest app or multiplexer: the IDE hosting claude in its
    # terminal is not the agent, and a child it reads through a pipe does not
    # end it (a pipe to it is a note that names the agent under it)
    def up_to_app(q):
        out = []
        for a in _ancestors(table, q):
            if _is_app(cmd_of(a)) or _MULTIPLEXER.match(cmd_of(a)):
                break
            out.append(a)
        return out
    ccwho_pipes = ({own} | set(subtree(own)) | set(up_to_app(own))) if own in table else set()

    def counted(p):
        # what p ends through: an app's main executable reads its helpers' pipes on
        # its fds 3+ and lives on when one ends - only its own stdio counts, as
        # for an agent (owner's choice, builder review 3); anything else, every
        # counted end it holds
        return stdio_of.get(p, set()) if _app_main(cmd_of(p)) else own_of.get(p, set())
    wrappers = {a for q in agents if q in table for a in up_to_app(q)} - agents - ccwho_pipes
    ends = agents | ccwho_pipes | wrappers
    linked_to, todo = {}, []
    for end in (sorted(agents, key=str) + sorted(ccwho_pipes - agents, key=str)
                + sorted(wrappers, key=str)):
        # an agent or ccwho itself: its own stdio; anything else that runs one:
        # its own counted ends; every link when its pipes were not read
        mine_ = stdio_of if end in agents or end == own else own_of
        for q in sorted(mine_.get(end, ()) if end in pipes_read else linked.get(end, ()), key=str):
            if q not in linked_to and q not in ends:
                linked_to[q] = (end, end)
                todo.append(q)
    while todo:
        p = todo.pop(0)
        # p ends when q does only through p's OWN counted end (a pipe or FIFO
        # on any fd, a socket on its stdio): the VS Code extension host keeps
        # its children's sockets on its fds 3+ and lives on. Not read: all links
        for q in sorted(counted(p) if p in pipes_read else linked.get(p, ()), key=str):
            if q not in linked_to and q not in ends:
                linked_to[q] = (p, linked_to[p][1])
                todo.append(q)

    def guard(root, members):
        """Why the tree may not go, or None: a hard guard on any member; for an
        agent, a top its session did not start. (Any note - a helper, a shell,
        anything not read - refuses an agent too, after the trees are chosen.)"""
        for q in members:
            why = untouchable(q)
            if why:
                return why
        # `claude -p x | tee`, `ccwho | tee | head`, an MCP server claude feeds:
        # a pipe to an agent or to this ccwho run, at any distance
        for q in members:
            if q in linked_to:
                hop, end = linked_to[q]
                via = f", and on to {printable(str(end))[:12]}" if end != hop else ""
                if end in wrappers:
                    return (f"{q} is piped to {printable(str(hop))[:12]}{via} - {_a(over_agent[end])}"
                            f" runs under {end}; killing it could end the agent")
                what = "this ccwho run" if end in ccwho_pipes and end not in agents else "an agent"
                return (f"{q} is piped to {printable(str(hop))[:12]}{via}, {what} - killing it"
                        f" could end {'this command' if what == 'this ccwho run' else 'the agent'}")
        # a dev build, a symlink, gemini, opencode: no name list covers every
        # agent, but an agent gives its children its own session id
        top = mark_sid(root)
        for q in members:
            if mark_sid(q) not in (None, top):
                return f"an agent runs here - {q} carries another session's mark"
        if agent and not is_mine(root):
            return f"your session did not start {root} - an agent kills only its own"
        return None

    def name_of(pid):
        return program_name(cmd_of(pid))

    def codex_host(q):
        """(the Codex host above q, None) - or (None, why) when another agent
        (a claude, a live session) is on the way up: what runs under it is its
        work, whatever mark it inherited - or (None, None) with no agent above."""
        thread = mark_sid(q)
        for a in _ancestors(table, q):
            kind = ("claude" if a in live else _agent_kind(cmd_of(a))
                    or ("an agent" if _ANY_AGENT.search(cmd_of(a)) else None))
            # the host serves the thread and carries no mark of it; a codex that
            # carries this thread's own mark was started inside it - another agent
            if kind == "Codex agent" and mark_sid(a) != thread:
                return a, None
            if kind:
                return None, f"{_a(kind)} runs above it ({a}) - its work, not the thread's"
        return None, None

    def doubt(q):
        """Why a session's computed kill leaves `q`'s tree to be named, or None."""
        cmd, kind = cmd_of(q), group.get(q)
        if kind and kind[0] == "unsure":
            return f"not sure: {printable(str(kind[2].get('why', '?')))}"
        if is_helper(cmd):
            return "it looks like a session's helper - that session may break"
        # what is between the session's own agent and q counts - a Claude
        # session's claude, or a Codex thread's host (it has no listed pid; its
        # host is the ChatGPT app, and every app's child "runs in an app")
        below = session_pid.get(chosen)
        if below is None and kind and kind[0] == "codex":
            below, why = codex_host(q)
            if why:
                return why
        if reason := _doubt(table, q, cmd, below):
            return reason
        if _person_shell(cmd):
            return "it is a shell someone may be working in"
        if _session_host(cmd):
            return f"{_name(cmd)} is a session host - someone may be using it"
        return None

    def notes_of(q, root, taking):
        """What ccwho doubts about `q`: said with the kill, never a refusal."""
        cmd, kind, out = cmd_of(q), group.get(q), []
        live_mark = mark_sid(q) in session_pid
        # the session the person chose: that it is live says nothing new
        # (not what runs under ANOTHER live session: the tree outranks its mark)
        picked = chosen is not None and mark_sid(q) == chosen and not (
            kind and kind[0] == "session" and kind[1] != chosen)
        if ((kind and kind[0] == "session") or live_mark) and not picked and not (
                agent and is_mine(q) and (not kind or kind[0] != "session" or kind[1] == mine)):
            out.append("it is the work of a live session")
        elif kind and kind[0] == "codex" and not picked:
            # the thread the person chose is open (its lock is held): no doubt
            out.append(codex_note)
        elif kind and kind[0] == "unsure":
            out.append(f"not sure: {printable(str(kind[2].get('why', '?')))}")
        unread = not marks_read or q not in marks
        if unread:
            out.append("ccwho could not read who started it - its environment was not read")
        elif kind is None and not marks[q]:
            out.append("no agent started it")
        if is_helper(cmd):
            out.append("it looks like a session's helper - that session may break")
        # a live session's work: only what is below its claude counts - the
        # terminal app above every claude is no reason to doubt what it started
        # - and a Codex thread's work: below its Codex host; another agent on
        # the way up is said
        below = session_pid.get(kind[1]) if kind and kind[0] == "session" else None
        if kind and kind[0] == "codex":
            below, why = codex_host(q)
            if why:
                out.append(why)
        if reason := _doubt(table, q, cmd, below):
            out.append(reason)
        if _person_shell(cmd):
            out.append("it is a shell someone may be working in")
        if _session_host(cmd):
            out.append(f"{_name(cmd)} is a session host - someone may be using it")
        if q not in pipes_read:
            out.append("its pipes were not read - it may be piped to a process that keeps running")
        for peer in sorted(linked.get(q, ()), key=str):
            # an agent or ccwho linked on its fd 3+ does not end (on its stdio,
            # the guard refused already): no note to put a person off
            if peer == q or peer in taking or peer in agents or peer == own:
                continue
            who = (name_of(peer) if peer in table
                   else "a process newer than the scan - it may be an agent")
            if peer not in pipes_read:
                fate = ", whose own pipes were not read - it may lead on to an agent"
            elif q in counted(peer):
                fate = ", which may end with it"
            else:
                fate = ""                   # its own end is not counted: it lives on
                if peer in linked_to and peer not in over_agent:   # it leads on to one: say which
                    end = linked_to[peer][1]
                    fate = (f" - it is piped on to an agent ({printable(str(end))[:12]})" if end in agents
                            else " - it is piped on to this ccwho run")
            if peer in over_agent:              # an app hosting one: said, not refused
                fate += f" - {_a(over_agent[peer])} runs under it"
            out.append(f"it is piped to {printable(str(peer))[:12]} ({who}){fate}")
        if conns is None:
            if q == root:
                out.append("its connections were not read - someone may be using it")
        else:
            if any(c[0] == q and not _loopback(c[3]) for c in conns):
                out.append("it talks to another machine - it may be serving someone")
            # a forked child holds the accepted socket of its parent's port
            for port in sorted({x for m in trees.get(root, [q]) for x in ports.get(m, [])}):
                for sock in conns:
                    spid, laddr, lport, raddr, rport = sock
                    if spid != q or lport != port:
                        continue
                    # the client is the exact other end - never the socket itself
                    want = (_plain_addr(raddr), rport, _plain_addr(laddr), lport)
                    clients = [c[0] for c in conns if c is not sock
                               and (_plain_addr(c[1]), c[2], _plain_addr(c[3]), c[4]) == want]
                    if clients and all(rport in ports.get(c, []) for c in clients):
                        # both ends listen: a client dialling from its own
                        # listening port (libp2p), or this is an outgoing
                        # connection to a server. ccwho cannot tell
                        out += [f"{name_of(c)} ({printable(str(c))[:12]}) may be connected to"
                                f" :{port} - or it is a server this one connects to"
                                for c in clients if c not in taking]
                        continue
                    if not clients:
                        out.append(f"a client ccwho cannot see is using :{port}")
                    for client in clients:
                        if client not in taking:
                            out.append(f"{name_of(client)} ({printable(str(client))[:12]})"
                                       f" is connected to :{port}")
        if not ports_read and q == root:
            out.append("the listening ports were not read - someone may be using it")
        said = []
        for n in out:                   # "not sure: it is an app" says "it is an app"
            if n not in said and f"not sure: {n}" not in said:
                said.append(n)
        return "; ".join(said)

    if own is None or own not in table:
        # the shell that runs ccwho is only known through ccwho's own process
        return nothing("ccwho cannot find its own process in the scan - nothing killed")
    # a parent that exited while ps ran leaves its children loose (they are
    # launchd's now). A loose subtree that holds nothing ccwho guards is no
    # hole in what matters; one holding an agent, ccwho or a marked process is
    loose = [q for q, (pp, _s, _c) in table.items() if pp not in (0, 1) and pp not in table]
    hidden = {m for q in loose for m in subtree(q)}
    if hidden & (agents | ccwho_chain | {q for q, m in marks.items() if m}):
        what = ("this ccwho run" if hidden & ccwho_chain else "an agent" if hidden & agents
                else "a process an agent started")
        return nothing(f"the process table was not read whole - a process whose parent"
                       f" was not read is {what}; nothing killed; run it again", unread=True)
    if agent and mine is None:
        return nothing("the session id given is not one - nothing killed")
    if agent and not marks_read:
        return nothing("the environments were not read - ccwho cannot tell what your"
                       " session started; nothing killed", unread=True)

    roots, spared = [], []
    if mode == "pid":
        target = target if isinstance(target, dict) else {"pid": target}
        pid = whole(target.get("pid"))      # 20.9, True, "²": no pid
        if pid is None:
            return nothing("no pid given")
        if pid <= 1:
            return nothing("that is no process ccwho would kill")
        if pid not in table:
            return {"kill": [], "spare": [spare(pid, f"{pid} already exited - nothing to do")]}
        listed, now = _norm(str(target.get("start") or "")), _norm(table[pid][1])
        if not listed or not now:
            return {"kill": [], "spare": [spare(pid, f"cannot prove {pid} is the same process"
                                                     " - not killed; run ccwho ps again")]}
        if listed != now:
            return {"kill": [], "spare": [spare(pid, f"{pid} is now a different process"
                                                     " - not killed; run ccwho ps again")]}
        roots = [pid]
    elif mode == "port":
        text = str(target).lstrip(":")
        port = int(text) if text.isascii() and text.isdigit() and len(text) < 6 else None
        if port is None:
            return nothing("not a port number")
        if not ports_read:
            return nothing("the listening ports were not read - nothing killed", unread=True)
        litter = {p["pid"] for p in att["left_behind"] if table.get(p["pid"], (0,))[0] == 1}
        for pid in sorted(p for p, held in ports.items() if port in held and p in table):
            # a holder under an orphan left behind goes with the orphan's tree
            top = ([pid] + list(_ancestors(table, pid)))[-1]
            root = top if top in litter else pid
            if root not in roots:
                roots.append(root)
        if not roots:
            return nothing(f"nothing holds :{port}")
    elif mode == "clean":
        if agent:
            return nothing("an agent cleans only what its own session started:"
                           " ccwho clean --mine")
        litter = {p["pid"] for p in att["left_behind"] if table.get(p["pid"], (0,))[0] == 1}
        roots = sorted(litter)
        inside = {q for r in roots for q in subtree(r)}
        spared += [dict(spare(p["pid"], f"{p['pid']} is not sure: {printable(str(p.get('why', '?')))}"
                                   f" - ccwho kill {p['pid']} if you mean it"),
                            outside=True)   # not clean's target: never a refusal
                   for p in att["unsure"] if p["pid"] not in inside]
        spared += [dict(spare(p["pid"], f"{p['pid']} was started by Codex - {codex_note};"
                                   f" ccwho kill {p['pid']} if you mean it"),
                            outside=True)
                   for p in att["codex"] if p["pid"] not in inside]
        spared += [dict(spare(p["pid"], f"{p['pid']} is not an orphan - ccwho kill {p['pid']} if"
                                   f" you mean it"),
                            outside=True)
                   for p in att["left_behind"] if p["pid"] not in inside]
        if not roots and not spared:
            return nothing("nothing was left behind")
    elif mode in ("mine", "session"):
        if mode == "mine" and not agent:
            return nothing("--mine is for an agent: run it from the session whose"
                           " processes to kill")
        if mode == "session" and not (isinstance(target, str) and _UUID.match(target)):
            return nothing("that is no session id - nothing killed")
        if target != mine and (agent or mode == "mine"):
            return nothing("an agent kills only its own session's processes")
        if not marks_read:
            return nothing("the environments were not read - ccwho cannot tell what the"
                           " session started; nothing killed")
        chosen = target
        # the tops of what the session started: never a session, an agent or
        # ccwho's own chain - what runs under those is a top of its own
        barred = live | {own} | above_ccwho | set(over_agent) | {
            q for q in table if _agent_kind(cmd_of(q)) or _ANY_AGENT.search(cmd_of(q))}
        # the tree outranks the mark: what runs under another live session is its
        # work, whatever mark it inherited
        ours = {q for q in table if q > 1 and mark_sid(q) == chosen and q not in barred
                and not (own in table and own in _ancestors(table, q))
                and not (mode == "session" and group.get(q, ("",))[0] == "session"
                         and group[q][1] != chosen)}
        roots = sorted(q for q in ours if table[q][0] not in ours)
        if not roots:
            return nothing("your session left nothing running" if mode == "mine"
                           else SESSION_LEFT_NOTHING)
    else:
        return nothing(f"unknown kind of kill: {printable(str(mode))[:20]}")

    # one root per tree: a parent and its worker share a listening socket; a
    # process of the agent's under one that is not
    top = set(roots)
    roots = [r for r in roots if not top & set(_ancestors(table, r))]
    trees = {}
    for root in roots:
        if root <= 1:                   # launchd holds a port or a mark: the machine
            spared.append(spare(root, f"{root} is no process ccwho would kill"))
            continue
        members = subtree(root)
        why = guard(root, members)
        if why:
            spared.append(spare(root, f"{root} and what runs under it: {why}"))
            spared += [spare(m, f"{m} is in {root}'s tree, which is spared: {why}")
                       for m in members[1:]]
        else:
            trees[root] = members
    # a session's work, computed: a tree ccwho doubts is named, as clean names
    # what it is not sure of - its MCP helper, a daemon, tmux, an app, a shell
    # (the owner's D12, 2026-09-27: the person confirms the rest, listed)
    for root in list(trees) if mode == "session" else ():
        why = next((d for q in trees[root] if (d := doubt(q))), None)
        if why:
            spared.append(dict(spare(root, f"{root} and what runs under it: {why}"
                                           f" - ccwho kill {root} if you mean it"),
                                # an agent asked for it: not taking it is a refusal
                                **({} if agent else {"outside": True})))
            del trees[root]
    while True:
        taking = {q for m in trees.values() for q in m}
        notes = {q: notes_of(q, root, taking) for root, m in trees.items() for q in m}
        # an agent: no person reads its notes, so a note is a refusal - it takes
        # only what ccwho has no doubt about. A tree dropped keeps running, which
        # may give another tree a note: again, until nothing changes
        doubted = [r for r, m in trees.items() if agent and any(notes[q] for q in m)]
        if not doubted:
            break
        for root in doubted:
            q = next(q for q in trees[root] if notes[q])
            why = f"{q}: {notes[q]} - no person is here to decide"
            spared.append(spare(root, f"{root} and what runs under it: {why}"))
            spared += [spare(m, f"{m} is in {root}'s tree, which is spared: {why}")
                       for m in trees[root][1:]]
            del trees[root]
    kill = [dict(proc(q), root=root, **({"note": notes[q]} if notes[q] else {}))
            for root, members in trees.items() for q in members]
    return {"kill": kill, "spare": spared}


kill_plan.__doc__ = _kill_plan.__doc__


def marked_of(env):
    """The session id in `env`'s mark, in the form kill_plan lists as "marked":
    what the signaller compares right before a signal."""
    mark = mark_of(env)
    return _shown_line(printable(mark[1])[:60]) if mark else None


def leaves_first(pids, table):
    """`pids` in the order a kill signals them: deeper in the tree first, so a
    child never outlives the parent that would reap it. A pid the table does
    not hold goes last, in its given order."""
    def depth(p):
        d, seen = 0, set()
        while p in table and p not in seen:
            seen.add(p)
            p, d = table[p][0], d + 1
        return d
    known = [p for p in pids if p in table]
    return sorted(known, key=lambda p: (-depth(p), p)) + [p for p in pids if p not in table]


# Why a confirmed pid is not signalled - the signaller decides "seen gone" by
# EXITED and OTHER (a new start: the process that was listed ended).
EXITED = "already exited - nothing to do"
OTHER = "now a different process - not killed; run ccwho ps again"
EXECED = "now runs another command - not killed; run ccwho ps again"


def still_to_kill(confirmed, fresh, table):
    """What the signaller may signal: the entries a person confirmed (from one
    kill_plan) that the fresh plan - the same target on a world read again -
    takes too, with the same start, command and mark. The fresh plan runs every
    guard again; this adds only that nothing unconfirmed is signalled.

    Returns {"go": fresh entries, leaves first; "spare": confirmed entries with
    "why"; "new": what the fresh plan takes that nobody confirmed - listed, not
    signalled}. `table` is the fresh world's."""
    fresh_kill = {e["pid"]: e for e in fresh.get("kill", [])}
    fresh_spare = {e["pid"]: e for e in fresh.get("spare", [])}
    go, spare, seen = {}, [], set()
    for e in confirmed:
        pid = e["pid"]
        seen.add((pid, e.get("start")))
        now = fresh_kill.get(pid) or fresh_spare.get(pid)
        start = now["start"] if now else printable(table[pid][1]) if pid in table else None
        if pid not in table:
            why = EXITED
        elif not e.get("start") or start != e["start"]:
            why = OTHER
        elif pid in fresh_kill and fresh_kill[pid].get("command") != e.get("command"):
            why = EXECED                    # an exec keeps pid, start and mark
        elif pid in fresh_kill:
            if fresh_kill[pid].get("marked") == e.get("marked"):
                go[pid] = fresh_kill[pid]
                continue
            why = "its session mark changed since the list - not killed"
        elif pid in fresh_spare:
            why = fresh_spare[pid]["why"]
        else:
            why = fresh.get("why") or "no longer part of this kill - not killed"
        spare.append(dict(e, why=_shown_line(why)))
    new = [e for e in fresh.get("kill", []) if (e["pid"], e["start"]) not in seen]
    return {"go": [go[p] for p in leaves_first(list(go), table)], "spare": spare, "new": new}


def port_report(ports, listen, table, signalled, ended=()):
    """One line per port a kill freed or did not: ":3000 is free", ":3000 still
    held by 22 esbuild (child of 21)". `listen` is pid -> ports read after the
    kill (None: not read - never "free"); `signalled` the pids signalled;
    `ended` those seen gone - a holder with such a pid is a new process, which
    `table` (read before the kill) cannot name. lsof lists only the user's own
    processes: "free" means no process of theirs holds it."""
    ended = set(ended)
    ports = sorted(set(ports))
    if not ports:
        return []
    if listen is None:
        return [" ".join(f":{p}" for p in ports) + " - ccwho could not read the ports again"]
    out = []
    for port in ports:
        holders = sorted(pid for pid, held in listen.items() if port in held)
        if not holders:
            out.append(f":{port} is free")
            continue
        names = []
        for h in holders:
            row = table.get(h) if h not in ended else None
            name = f"{h} {safe_command(row[2])}" if row else str(h)
            if row and row[0] in signalled:
                name += f" (child of {row[0]})"
            names.append(name)
        out.append(f":{port} still held by " + ", ".join(names))
    return [_shown_line(line) for line in out]
