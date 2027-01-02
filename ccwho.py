#!/usr/bin/env python3
"""ccwho - which Claude Code session needs you, and what is it about.

On a terminal, `ccwho` with no arguments opens the live list. With options, or
piped, it prints the table (--json: the rows as JSON).
"""
# The runner and the commands. The rules live in ccwho_engine.py and the modules
# it imports, reloaded on every tick of the live list, so you can edit them while
# the list is open and the next tick picks them up without a restart.
# Same model as watch_loop: thin loop, hot-reloaded engine, state carried
# between iterations rather than held inside the engine. --help prints the
# docstring above.
from __future__ import annotations

import contextlib
import errno
import fcntl
import io
import json
import math
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import uuid

import ccwho_engine as engine
import ccwho_index as index
import ccwho_directory as directory
import ccwho_setup as setup
import ccwho_usage as usage

DIM, RESET = "\033[2m", "\033[0m"


# Things you asked for (open, a ccwho:// link, restore) go straight to the terminal app -
# they are one at a time by nature, unlike the background asks behind
# engine.terms.ask - but never without a deadline: an osascript with none waits
# as long as a stuck app does, which is forever (2026-09-29).
# 20 s, not the list's 8 (FOCUS_DEADLINE): a command waits where you typed it,
# while the list must stay responsive and says so on the screen.
ACTION_DEADLINE = 20.0


MAY_STILL_RUN = "the launch may still run"   # in every line about such a launch: `o` looks for it
_APP_KEY = re.compile(r"[a-z0-9]{1,32}")    # a terms.App.key in a claim record
RECEIVER_GONE = ("-609", "-600")  # connection invalid, not running: the event died with it
CUT_OFF = "cut off when"          # the same
AUTOMATION = "allow it under System Settings > Privacy > Automation"


def may_still_run(app):
    return f"{MAY_STILL_RUN}; if it does not appear, restart {app.label}"


def cut_off(app):
    return f"{CUT_OFF} {app.label} quit"


def _not_recorded(sids):
    """Why a launch of these was not recorded: what the claim dir, its lock or
    the send lock said (_unrecorded), else where to look."""
    why = next((w for sid, w in _unrecorded().items() if sid in sids and w), None)
    return ("could not record the launch in ccwho's own dir - not sending it ("
            + (why or f"check that {os.path.join(ccwho_dir(), 'launching')} can be written") + ")")


def launch(app, script, deadline, sids):
    """Run an osascript that starts sessions in `app` (a terms.App): (result,
    "") when the app ran all of it, else (None, what to tell the user).

    The launch's send lock is taken (_hold_send), and every claim in `sids`
    marked unresolved, naming it and the app, with no copy of it named yet
    (any of ours holds it), BEFORE the event is sent: a timeout, -1712 from
    inside the app,
    Ctrl-C or a closed terminal leaves the event queued there - a killed
    osascript does not cancel it - and a retry would start the session
    twice. osascript holds the lock too (_send): a launcher that dies mid-send
    leaves it held while its osascript runs. Then, by outcome:
    - all of it ran (rc 0): launched (claim_launched), held until seen, or
      LAUNCH_CLAIM_SECONDS - and against any decision made before it;
    - nothing was sent - an error raised in Popen's constructor before any
      process was made (its pipes, fork, an argument refused), or after exec
      reported the program could not run (_being_made) - or the app refused
      Apple Events (-1743) at the script's first event (engine.terms.AE_PROBE,
      which writes nothing): the claims go (drop_claims);
    - the app quit during it (-600/-609): the event died with it, and what it
      opened may still start (App.shells_outlive_it) - held
      LAUNCH_CLAIM_SECONDS, cut off (claim_launched);
    - anything else - a timeout, -1712, a signal, -1743 after the first
      event, an error after a write (a window closing while the pane-fill
      script walks them), an error raised after osascript's process was made
      (before exec's report, or while its output was read), whatever its
      errno, or one that cannot be placed: unresolved, bound to the copy of
      the app a table taken after the send shows - to each of them, when it
      shows two of ours (_sent). A process Popen's constructor made is first ended and
      reaped when it can be (_ended), as subprocess.run ends one it gives up
      on, and only then are the claims bound; on Ctrl-C, only when its
      process is found and shown ended (_popen_in). One that cannot be
      ended, or found, leaves the record made before the send, which names
      its send lock: held while that lock is (_sending), dated when it is let
      go (_dated).
    A launch that cannot be recorded is not sent."""
    if _unrecorded().keys() & set(sids):
        # its claim could not be written: nothing to mark, nothing to send
        drop_claims(sids)
        return None, _not_recorded(sids)
    send = None
    try:
        try:
            send = _hold_send()
        except OSError as ex:
            for sid in sids:
                _unrecorded()[sid] = _said(ex)      # _not_recorded says why
        # the first mark that cannot be written ends it: all of them go
        marked = send is not None and all(claim_unresolved(sid, None, send=send[0], app=app.key)
                                          for sid in sids)
    except BaseException:
        # Ctrl-C while marking: nothing was sent
        if send:
            _let_go_send(send)
        drop_claims(sids)
        raise
    if not marked:
        elsewhere = any(_theirs(sid) for sid in sids)
        if send:
            _let_go_send(send)
        drop_claims(sids)                  # nothing was sent: none of them may hold
        return None, ("a session in it is running now, or another ccwho is opening it"
                      " - not sending it" if elsewhere else _not_recorded(sids))
    # from here a Ctrl-C - in the send, or in what records it, or later in
    # the same command - may leave a launch running: _interruptible says so.
    # Never cleared: an earlier send of the command may have run
    _LOCAL.send_began = True
    try:
        return _send(app, script, deadline, sids, send[1])
    finally:
        _let_go_send(send)


def launch_in_tabs(app, items, deadline, fill=None):
    """Reopen sessions in an app told by its own tool (App.by_tool): `items` is
    [(session id, resume line)], a new tab each. ([the ids opened], [what went
    wrong]).

    `fill`: session id -> the pane (terms.Rex.panes_by_tty) it is resumed in
    instead. One whose pane is no longer at its shell is taken out of `fill`, and
    gets a tab: nothing was typed there. One whose line may have been typed never
    gets a second place.

    The claims are the caller's (claim_launch). Making a tab runs nothing. From
    the moment its line is sent it may run, whatever is heard back, so each
    claim is marked launched BEFORE that (held until seen running, or
    LAUNCH_CLAIM_SECONDS, also when this ccwho dies in between); an app's tool
    leaves nothing queued behind it, as an Apple Event does, so that is enough.
    One that got no tab, or no time, or could not be marked, lets go of its
    claim."""
    sids = [sid for sid, _line in items]
    opened, wrong, marked = [], [], []
    if _unrecorded().keys() & set(sids):
        drop_claims(sids)
        return opened, [_not_recorded(sids)]
    end = time.monotonic() + deadline
    fill = {} if fill is None else fill

    def left():
        return max(0.0, end - time.monotonic())

    def send(places, type_it, why_not=None):
        """Each ((session id, line), place): typed there once, its claim marked
        before - if `why_not` has nothing against that place."""
        for at, ((sid, line), place) in enumerate(places):
            if not left():
                wrong.append(f"no time was left to open {len(places) - at} of them - nothing was sent there")
                break
            if why_not and why_not(place, left()):
                del fill[sid]
                continue
            if not claim_launched([sid], app=app.key):
                wrong.append("a session in it is running now, or another ccwho is opening it"
                             " - not sending it" if _theirs(sid) else _not_recorded([sid]))
                continue
            marked.append(sid)
            _LOCAL.send_began = True            # as launch's: a Ctrl-C says it may run
            why = type_it(place, line, left())
            if why:
                wrong.append(f"{why} - {MAY_STILL_RUN}; try again in {int(LAUNCH_CLAIM_SECONDS)} s"
                             " if it does not appear")
            else:
                opened.append(sid)
    try:
        in_panes = [(item, fill[item[0]]) for item in items if item[0] in fill]
        if in_panes:
            send(in_panes, app.type_over, app.still_at)
        rest = [item for item in items if item[0] not in fill]
        if rest:
            tabs, trouble = app.tabs(len(rest), left())
            send(list(zip(rest, tabs)), app.type_line)
            if trouble:
                wrong.append(trouble)
    finally:
        drop_claims([sid for sid in sids if sid not in marked])
    return opened, wrong


def _being_made(ex):
    """The Popen whose constructor `ex` was raised in - while subprocess.run
    was still making osascript's process - else None: raised after (while
    its output was read, or it was waited for), or where this cannot tell.
    Told by where it was raised, never by its errno: fork's EAGAIN is
    poll(2)'s too."""
    tb = ex.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code is subprocess.Popen.__init__.__code__:
            return tb.tb_frame.f_locals.get("self")
        tb = tb.tb_next
    return None


def _never_ran(p):
    """Did osascript never run, by the Popen an error was raised in the
    making of (_being_made)? None was made (its pipes, fork, an argument
    refused), or exec reported it could not run and it was reaped. False for
    None: raised after, or where _being_made cannot tell."""
    return p is not None and (not getattr(p, "_child_created", True)
                              or getattr(p, "returncode", None) is not None)


_RUN_CODE = subprocess.run.__code__      # subprocess.run's own, taken at import


def _popen_in(ex):
    """The Popen `ex` was raised with, from its frames: the one whose
    constructor raised it (_being_made), else subprocess.run's own
    (`process`, once made) - else None, where this cannot tell (raised on
    run's `with` line, or by a fake run)."""
    made = _being_made(ex)
    if made is not None:
        return made
    tb = ex.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code is _RUN_CODE:
            p = tb.tb_frame.f_locals.get("process")
            if isinstance(p, subprocess.Popen):
                return p
        tb = tb.tb_next
    return None


def _interrupted(ex):
    """The interrupt (Ctrl-C) `ex` was raised while handling - one in its
    chain (__context__, __cause__) that is no Exception - else None. It may
    hide a Ctrl-C that landed between Popen's fork and its note of the
    child; and the command it would have stopped must still stop."""
    seen, e = set(), ex.__context__ or ex.__cause__
    while e is not None and id(e) not in seen:
        if not isinstance(e, Exception):
            return e
        seen.add(id(e))
        e = e.__context__ or e.__cause__
    return None


def _ended(p):
    """Is the send's process p ended - killed and reaped here, as
    subprocess.run ends one it gives up on? p is the one _popen_in finds:
    the one Popen's constructor left, or subprocess.run's own (a Ctrl-C in
    its clean-up can leave it running). Ended only when it can be shown to
    be: its returncode, which
    only reaping sets (read as a Popen of another CPython may lack it).
    False when it could not be ended: the send is then not recorded as over
    (_sent) - the record made before it names the send lock, which that
    process holds, and holds while it runs (_sending). True for None: a
    caller whose None means "cannot tell" must not take it for ended."""
    if p is None:
        return True
    with contextlib.suppress(Exception):
        p.kill()
        p.wait()
    return getattr(p, "returncode", None) is not None


def _send(app, script, deadline, sids, lock):
    """launch's send, with its send lock held - by osascript too."""
    try:
        # errors="replace": decoding comes after osascript ran - a byte the
        # locale cannot read must not look like nothing was sent
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True,
                           errors="replace", timeout=deadline, pass_fds=(lock,))
    except subprocess.TimeoutExpired:
        _sent(sids, app)
        return None, f"{app.label} did not answer in {deadline:g}s - {may_still_run(app)}"
    except (OSError, ValueError, TypeError) as ex:
        # the type only: the list's `o` shows this line, and an error's text
        # can hold a path
        p = _being_made(ex)
        stop = _interrupted(ex)
        if _never_ran(p) and stop is None:
            # no process was made, or exec reported it could not run (and it
            # was reaped): osascript never ran, nothing was sent. (_never_ran
            # reads "no child noted" as none made: an error of these kinds
            # comes only from what Popen calls - never between its fork and
            # its note of the child, as a Ctrl-C can. One raised while a
            # Ctrl-C was handled - a pipe closed as it unwound - may hide one
            # that landed there: then it is no proof, and the claims stay)
            drop_claims(sids)
            return None, f"could not drive {app.label} ({type(ex).__name__})"
        # the send's process - being made, or subprocess.run's own - ended
        # before the claims are bound; none found: bound only when no Ctrl-C
        # was hidden (then subprocess.run ended its own)
        q = _popen_in(ex)
        if _ended(q) if q is not None else stop is None:
            _sent(sids, app)                    # it may have run: its event may be out
        if stop is not None:
            raise stop                          # the Ctrl-C it hid: the command stops
        return None, f"could not drive {app.label} ({type(ex).__name__}) - {may_still_run(app)}"
    except BaseException as ex:
        # Ctrl-C: it may still run. (A closed terminal kills us without a
        # word: the record made before the send holds then.) The send is
        # recorded as over only when its process is found and shown ended
        # (_popen_in, _ended). A Ctrl-C between Popen's fork and its note of
        # the child, or on subprocess.run's `with` line, leaves a process of
        # ours running with the send lock that nothing names: the record made
        # before the send names that lock - held while it is held
        # (_sending), dated when it is let go (_dated). (Shown ended: a
        # returncode, which only reaping a child sets - one whose fork was
        # never noted has no pid to kill or reap.)
        p = _popen_in(ex)
        if p is not None and _ended(p):
            _sent(sids, app)
        raise
    if r.returncode == 0:
        claim_launched(sids, app=app.key)
        return r, ""
    # its code, never its text: the list shows this line, and osascript's
    # message quotes data (paths, tab names)
    terms = engine.terms
    code = terms.ae_error_code(r.stderr)
    if code == terms.AE_NOT_PERMITTED and terms.ae_error_at(r.stderr, script, terms.AE_PROBE):
        # refused at the script's first event, which writes nothing
        drop_claims(sids)
        return None, f"{app.label} refused ({code}) - nothing was sent; {AUTOMATION}"
    if code in RECEIVER_GONE:
        # the event died with its receiver; windows opened before may start:
        # held LAUNCH_CLAIM_SECONDS, never on an iTerm2 started since
        claim_launched(sids, cut_off=True, app=app.key)
        # only an app whose shells outlive it can leave something to start
        may = " - what it opened may still start" if app.shells_outlive_it else ""
        return None, f"the launch was {cut_off(app)} ({code}){may}; try again in {int(LAUNCH_CLAIM_SECONDS)} s"
    _sent(sids, app)
    if code == terms.AE_TIMED_OUT:
        return None, f"{app.label} did not answer ({code}) - {may_still_run(app)}"
    if code == terms.AE_NOT_PERMITTED:
        # after the first event - or no telling where: what came before the
        # refusal may have been written (the pane fill walks on after its
        # write), so what may run holds
        where = " part way through" if terms.ae_error_start(r.stderr) is not None else ""
        return None, f"{app.label} refused ({code}){where} - {AUTOMATION}; {may_still_run(app)}"
    # killed by a signal, failed with no code, or failed after a write
    how = code or ("stopped by a signal" if r.returncode < 0 else f"exit {r.returncode}")
    return None, f"{app.label} did not finish ({how}) - {may_still_run(app)}"


def _sent(sids, app):
    """The send is over and its launch may still run: the claims are bound to
    the copies of `app` a table taken now shows - the one that got the event,
    or its restart; all of them when it shows two of ours, as the one `tell
    application` picked is not known - and dated the end of the send, so that
    no table from before it can bind or release them. When the table shows
    none, or cannot be read, the record from before the send stays: it names
    its send lock, and is dated when that is first seen let go of (_dated);
    any copy of that app of ours holds it."""
    shown = app.pids(engine.terms.app_snapshot())
    if shown:
        for sid in sids:
            claim_unresolved(sid, shown, app=app.key)


def scan(cache=None, status=None, eng=None, session_apps=True, samples=None):
    """engine.collect(), and every session it sees running - a parked terminal
    too - lets go of its launch claim (release_claims). From the moment the
    scan STARTED: a claim made while `claude agents` was being read may be a
    new launch of a session that has ended since. That moment is
    status["seen_at"]: what a caller decides from these rows, it decided then.
    `eng` is the engine to scan with (a test's stand-in; ccwho's own by default).
    `session_apps`, `samples`: engine.collect's (0 for a scan that shows no
    stuck work: a sample takes about 1.5 s)."""
    eng = engine if eng is None else eng
    seen_at, seen_mono = time.time(), _mono()
    if status is not None:
        status["seen_at"], status["seen_mono"] = seen_at, seen_mono
    # given only when off: a caller of collect that does not know it is not
    # made to (an older engine, a test's stand-in)
    given = dict({} if session_apps else {"session_apps": False},
                 **({} if samples is None else {"samples": samples}))
    rows, fleet = eng.collect(cache=cache, status=status, **given)
    release_claims({*eng.live_ids(rows), *engine.codex_shown(fleet)}, seen_at, seen_mono)
    return rows, fleet


def restore_deadline(windows):
    """A window per session, dozens of them: time for each, not one for all."""
    return 30.0 + 5.0 * max(1, windows)


def _focus(row):
    """Focus the terminal window a running session is in: in the app whose tab
    shows it (D9). `ccwho open` decided it has one (engine.resolve_open)."""
    tty = row.get("tty", "")
    # the app whose tab shows it (D9); none for a tty no app ccwho knows shows
    app = engine.terms.app_of(row)
    if app is None:
        print(f"ccwho open: {engine.terms.no_app(tty)}", file=sys.stderr)
        return 1
    out = engine.terms.focus(app, tty, ACTION_DEADLINE)
    if out.startswith(engine.terms.WENT):
        print(out)
        return 0
    print(f"ccwho open: {out}", file=sys.stderr)
    return 1


def not_read_whole(status):
    """What a scan could not read, in words - "" when it read every source of
    sessions. A listing with a hole still prints what it has, says this, and
    exits 4 (D14). A key the scan did not set is no hole (a stand-in collect)."""
    holes = [] if status.get("source_ok", True) else ["`claude agents --json` could not be read whole"]
    bad = status.get("session_files_bad", 0)
    if bad is None:
        holes.append("the session files could not be read")
    elif bad:
        holes.append(f"{bad} session file{'s' if bad != 1 else ''} could not be read")
    return ", and ".join(holes)


def show(argv):
    """What was this session working on? The answer without opening it.

    The recap the harness already wrote leads, because it is the only line that
    was written to answer this exact question - but never without its age and the
    turns since, or a two-day-old recap reads as the current state of the work.
    """
    want_json = "--json" in argv
    query = " ".join(a for a in argv if not a.startswith("-"))
    me = None if query else engine.agent_id(os.environ)
    if not query and me is None:
        print("ccwho show: name a session (this is not a Claude Code session):"
              " ccwho show <session>", file=sys.stderr)
        return 2
    cache, status = {}, {}
    rows, fleet = scan(cache=cache, status=status, samples=0)     # saved verdicts (D18)
    hole = not_read_whole(status)
    entry = {}
    if me is not None:
        # the caller's own session (D6), from the sessions each row answers for:
        # a terminal that parked its job has no row, and the job's row is its
        hits = [r for r in rows if me in engine.answers_for(r)][:1]
        if not hits:
            if hole:
                print(f"ccwho show: this session ({me[:8]}) is not among the running sessions"
                      f" - {hole}, so it may be running; rerun", file=sys.stderr)
                return 4
            print(f"ccwho show: this session ({me[:8]}) is not among the running sessions"
                  " - name one: ccwho ls", file=sys.stderr)
            return 1
        entry = fresh_index().get(hits[0].get("sessionId"), {})
    else:
        # One of a running session's own names - its id, its name, its tty -
        # is that session: a word that others said, or a part of a title, does
        # not make it a question (D12). One that names two is refused
        row, rc = _named_one("show", query, rows)
        if rc:
            return rc
        hits = [row] if row else []
        if not hits:
            # Not running is not gone: the transcript is still on disk, and so is the
            # answer to "what was that one about".
            hits, ended = matches(query, rows, everything="--all" in argv)
            hits = hits + ended
            if engine._LINK_SESSION_ID.match(query):
                # a whole id is that session, not another whose words hold it
                hits = [h for h in hits if str(h.get("sessionId") or "").lower()
                        == query.lower()]
        if hits:
            entry = fresh_index().get(hits[0].get("sessionId"), {})
    if not hits:
        if hole:
            print(f"ccwho show: no session matches {query!r} - {hole}, so it may be running;"
                  " rerun", file=sys.stderr)
            return 4
        print(f"ccwho show: no session matches {query!r} - see the names: ccwho ls",
              file=sys.stderr)
        return 1
    if len(hits) > 1:
        print(f"ccwho show: {query!r} matches {len(hits)} sessions - be more specific:",
              file=sys.stderr)
        for line in engine.pick_lines(hits):
            print(f"  {line}", file=sys.stderr)
        _name_one_by_id("show", hits[0], rows)
        return 2
    # the account it spends, as `ls --json` says it: a lookup records nothing
    snap = with_usage(rows, fleet, record=False)["usage"]
    row = dict(hits[0], **usage.row_account(snap, hits[0].get("sessionId", "")))
    head, tail, _mtime = engine.read_windows(row.get("sessionId", ""), cache=cache)
    b = engine.brief.build(head, tail, session=row,
                           now=engine.now_iso(), as_records=engine.as_records)
    # The index read the WHOLE transcript once; the brief reads a head and a tail
    # window. A recap in the unread middle belongs to the index, and dropping it
    # here would lose the very line that found the session.
    if entry.get("recap") and (not b["recap"] or entry.get("recap_ts", "") > b["recap_ts"]):
        b["recap"] = entry["recap"]
        b["recap_ts"] = entry.get("recap_ts", "")
        b["recap_age"] = engine.brief.age_between(b["recap_ts"], engine.now_iso())
        b["turns_since_recap"] = entry.get("turns_since_recap", 0)
    if want_json:
        # the session's record, as in `ls --json` (its title the table's), and
        # the brief around it; `aka` goes: its names are core keys
        rec = engine.session_record(hits[0], snap, ended=hits[0].get("attention") == "ended",
                                    sure=not hole, now_lines=_stored_lines()["now"],
                                    me=engine.agent_id(os.environ))
        out = dict({k: v for k, v in b.items() if k != "aka"},
                   **{k: rec[k] for k in engine.SESSION_CORE})
        print(json.dumps(out, indent=2))
        return 0
    print(engine.render_brief(b, row, color=sys.stdout.isatty()
                              and "NO_COLOR" not in os.environ and "--no-color" not in argv))
    return 0


UI_RESTART = 42             # what ccwho_ui exits with when you press R
UI_HIDDEN = 44              # ... and when q hid the pane that run_ui named
SHOWN_WAIT = 2.0            # seconds to learn if Rex's quick terminal is shown


def find_uv():
    """uv on PATH, or wherever it installed itself. "" when it is not here.

    A hotkey window has iTerm2's environment, and iTerm2 was started by the
    Dock: no homebrew on PATH, so `uv` is not found, the list never starts, and
    the window closes reporting nothing.
    """
    return engine.find_tool("uv")


def wait_for_a_key():
    """Hold a window open so the line above can be read."""
    try:
        input("\npress return to close this window ")
    except (EOFError, KeyboardInterrupt, OSError):
        pass


def hotkey_window(argv):
    """The list, started by the hotkey rather than by you.

    The difference that matters: nobody typed this, so nobody is watching a
    shell prompt afterwards. If the list cannot start, the window would close
    with the reason unread, and iTerm2 would report only "a session ended very
    soon after starting" - which is what it did.

    q ends the window, so the size it had goes into the profile for the next.
    """
    rc = run_ui()
    if rc:
        wait_for_a_key()
    else:
        remember_window_size()
    return rc


def terminal_size():
    """(columns, rows) of the terminal this runs in, None when it is not one.
    The hotkey profile never opens in a tab, so this is the window's size (a
    pane's, if you split the window)."""
    try:
        size = os.get_terminal_size()
    except (OSError, ValueError):
        return None
    return size.columns, size.lines


def remember_window_size():
    """Put the window's size into the hotkey profile - only from the hotkey
    window: `ccwho hotkey` tried by hand in a tmux pane is another size, and
    setup keeps whatever size is there. Nothing here may stop q: a profile
    that cannot be read or written is left as it is."""
    size = terminal_size()
    if not size or not setup.in_hotkey_window(os.environ):
        return
    path = setup.profile_path(setup_home())
    try:
        with open(path, encoding="utf-8") as fh:
            text = setup.with_window_size(fh.read(), *size)
        if text is not None:
            write_atomic(path, text)
    except (OSError, UnicodeDecodeError):
        pass


def in_rex_pane(env):
    """The Rex pane this runs in, "" when it is not directly in one: a program
    started from a pane inherits its REX_BLOCK, and a multiplexer is in between."""
    if env.get("TERM_PROGRAM") != "rex" or env.get("TMUX") or env.get("STY"):
        return ""
    return env.get("REX_BLOCK") or ""


def live_list():
    """Bare `ccwho`. Rex's hotkey only shows and hides its quick terminal: it
    runs nothing, and tells nobody. So there the list hides it on q, and this waits
    in it for the focus and starts the list again, from the code on disk - as q and
    the hotkey do in iTerm2. Ctrl+Q, or a Rex that does not hide it, ends in the shell."""
    pane = in_rex_pane(os.environ)
    if not pane:
        return run_ui()
    # behind the list: what you see if you show the window while the old one ends
    sys.stdout.write("ccwho: one moment\r")
    sys.stdout.flush()
    rc = run_ui(hides=pane)
    sys.stdout.write("\x1b[K")
    if rc != UI_HIDDEN:
        return rc
    if wait_to_be_shown(lambda: engine.terms.REX.quick_is_shown(SHOWN_WAIT)):
        os.execv(sys.executable, [sys.executable, *sys.argv])
    return 0


FOCUS_OUT = b"\x1b[O"            # and ESC [ I when it gets the focus


def wait_to_be_shown(is_shown):
    """Wait in a hidden window until it has the focus again, or a key: True.
    False for ctrl-C and ctrl-D. It may be shown already: the list takes a
    while to end, so `is_shown()` is asked once, after the terminal is."""
    fd = sys.stdin.fileno()
    try:
        before = termios.tcgetattr(fd)
    except termios.error:
        return False

    def say(text):
        sys.stdout.write(text)
        sys.stdout.flush()
    try:
        tty.setcbreak(fd)
        # the terminal says when it gets and loses the focus
        say("\x1b[?1004h\r\x1b[Kccwho: the hotkey, or any key, opens the list again - Ctrl+C for the shell")
        if is_shown():
            return True
        got = b""
        while True:
            more = os.read(fd, 1024)
            if not more or b"\x04" in more:
                return False
            got = (got + more).replace(FOCUS_OUT, b"")
            if got in (b"\x1b", b"\x1b[") and select.select([fd], [], [], 1.0)[0]:
                continue                # the rest of it
            if got:
                return True
    except KeyboardInterrupt:
        return False
    finally:
        say("\x1b[?1004l\r\x1b[K")
        termios.tcsetattr(fd, termios.TCSADRAIN, before)


def run_ui(hides=""):
    """Hand over to the TUI. uv fetches Textual from the script's own header, so
    there is no virtualenv to make - but if uv is missing, say that in one line
    rather than dying in an import."""
    ui = os.path.join(os.path.dirname(os.path.realpath(__file__)), "ccwho_ui.py")
    uv = find_uv()
    if not uv:
        print("ccwho: the live list needs uv (it fetches Textual for you):",
              file=sys.stderr)
        print("  brew install uv          # then run ccwho again", file=sys.stderr)
        print("  ccwho ls                 # the one-shot table needs nothing",
              file=sys.stderr)
        return 1
    while True:
        done = subprocess.run([uv, "run", "--quiet", "--script", ui],
                              env={**os.environ, "CCWHO_HIDE_PANE": hides} if hides else None)
        if done.returncode != UI_RESTART:
            return done.returncode
        # R: the code on disk changed under a window that stays open for days


# ------------------------------------------------------------- ccwho setup
# One command for a new machine: the applet, the autosave job, and a key that
# brings the list up over whatever you are doing. Everything it decides is in
# ccwho_setup and tested there; this is the part that writes, prints, and asks.

# The tests need setup to write somewhere that is not the real home. A FLAG
# would let a real user install another account's paths into their own launchd
# domain, so this is an environment variable the help never mentions instead.
TEST_HOME_VAR = "CCWHO_TEST_HOME"


def setup_home():
    return os.environ.get(TEST_HOME_VAR) or os.path.expanduser("~")


def repo_dir():
    """Where ccwho's own files are - the template and install-handler.sh live
    beside the runner, wherever it was cloned."""
    return os.path.dirname(os.path.realpath(__file__))


def ccwho_bin():
    """The name to put in a plist or a profile. `ccwho` on PATH if that is this
    same file (the usual symlink install), else this file itself - never a name
    that resolves to somebody else's copy."""
    link = shutil.which("ccwho")
    if link and os.path.realpath(link) == os.path.realpath(__file__):
        return link
    return os.path.realpath(__file__)


SETUP_FLAGS = {"--yes", "-y", "--no-hotkey", "--no-list", "--hotkey", "--proof",
               "--usage", "--no-usage", "--history", "--no-history"}


def history_setup(on):
    """--history, --no-history: may ccwho read the shell's history? One switch
    on disk, and nothing else of setup: the words it learned go at once."""
    try:
        done = engine.starts.turn(engine.starts_dir(), on)
    except OSError as ex:
        print(f"ccwho setup: could not save: {ex.strerror or type(ex).__name__}", file=sys.stderr)
        return 1
    if not done:
        print("ccwho setup: could not save: another ccwho is writing - run it again", file=sys.stderr)
        return 1
    print("the shell history is read again, for the word that starts each session" if on else
          "the shell history is not read any more, and the start words it gave are gone."
          " Sessions on another account are still marked.")
    return 0


def setup_cmd(argv):
    """Install what ccwho needs, say what was already there, end in the list."""
    # An option setup does not know is refused rather than ignored. This is the
    # door that a --home would come back through, and a --home would install one
    # account's paths into another account's launchd domain.
    unknown = [a for i, a in enumerate(argv)
               if a.startswith("-") and a not in SETUP_FLAGS
               and not (i and argv[i - 1] in ("--hotkey", "--proof"))]
    if unknown:
        print(f"ccwho setup: unknown option(s): {' '.join(unknown)}", file=sys.stderr)
        print(f"usage: ccwho setup [--yes] [--hotkey {setup.DEFAULT_HOTKEY}]"
              " [--no-hotkey] [--no-list] [--usage | --no-usage]"
              " [--history | --no-history]", file=sys.stderr)
        return 2
    if "--usage" in argv and "--no-usage" in argv:
        print("ccwho setup: --usage and --no-usage cannot both be meant", file=sys.stderr)
        return 2
    if "--history" in argv and "--no-history" in argv:
        print("ccwho setup: --history and --no-history cannot both be meant", file=sys.stderr)
        return 2
    if "--history" in argv or "--no-history" in argv:
        return history_setup("--history" in argv)
    # Run BY the hotkey window, not by a person: record the nonce setup is
    # waiting on, then become the list, so the first press is already useful.
    if "--proof" in argv:
        nonce = _arg(argv, "--proof", "")
        if not nonce:
            print("ccwho setup: --proof needs the nonce setup is waiting for"
                  " (setup puts it there itself)", file=sys.stderr)
            return 2
        setup.write_proof(ccwho_dir(), nonce)
        return hotkey_window([])       # a proof window dies as silently as any

    yes = "--yes" in argv or "-y" in argv
    home = setup_home()
    hotkey = _arg(argv, "--hotkey", setup.DEFAULT_HOTKEY)
    if hotkey not in setup.HOTKEYS:
        print(f"ccwho setup: no hotkey called {hotkey!r}. Choose one of: "
              + ", ".join(sorted(setup.HOTKEYS)), file=sys.stderr)
        return 2

    facts = setup.gather(ccwho_dir=ccwho_dir(), home=home)
    facts["uv"] = shutil.which("uv") or ""
    facts["hotkey_installed"] = setup.hotkey_current(
        home, setup.hotkey_profile(setup.window_command(ccwho_bin()),
                                   hotkey=hotkey))
    # "Installed" is not "working": a job whose ccwho moved loads, runs, finds
    # nothing and exits 0, and an applet can claim ccwho:// while calling a copy
    # that was deleted. Both read as done unless we look.
    facts["autosave_current"] = setup.plist_matches(
        read_text(autosave_plist_path(home)), render_autosave(home) or "")
    facts["handler_current"] = setup.handler_target(handler_script()) == ccwho_bin()
    steps = setup.setup_plan(facts)

    for s in steps:
        print(f"{setup.step_mark(s)} {s['name']:<20} {s['detail']}")
        if setup.step_mark(s) == "note":
            print(f"     {s['fix']}")
        if s["todo"] and s["blocking"]:
            print(f"\n{s['fix']}")
            return 1                 # nothing is written on a machine that cannot work
    print()

    todo = {s["name"] for s in steps if s["todo"]}
    did = []
    if "uv" in todo:
        print("the live list needs uv: brew install uv   (everything else still works)\n")

    if "hotkey reach" in todo:
        # Ask the way any app asks: by trying to use it. macOS raises the
        # dialog, attributed to iTerm2 - the app that needs the permission,
        # because it is the one that registers the key grab.
        print("asking macOS for Accessibility (the dialog names iTerm)...")
        if setup.ask_for_accessibility():
            did.append("Accessibility granted")
        else:
            print("  not granted. System Settings > Privacy & Security >"
                  " Accessibility > iTerm, then run ccwho setup again.")

    if "ccwho:// handler" in todo:
        rc = install_handler()
        if rc:
            print("ccwho setup: the ccwho:// handler could not be registered",
                  file=sys.stderr)
            return 1
        did.append("registered the ccwho:// handler")

    if "autosave job" in todo:
        rc = install_autosave(home)
        if rc:
            return 1
        did.append("loaded the autosave job (every 15 minutes, and at login)")

    for line in did:
        print(line)

    # Subscription usage comes from a statusLine in each interactive config dir.
    # The one step that writes another tool's file: it shows the diff and asks.
    roots, skipped = usage_roots()
    wrote = []
    usage_setup(roots, skipped, yes=yes,
                mode="off" if "--no-usage" in argv else "on" if "--usage" in argv else "",
                changed=wrote)
    # and the two skills that make a session use the directory
    skills_setup(roots, yes=yes, changed=wrote)
    rex_setup(yes=yes, changed=wrote)

    # Said, never done: quitting iTerm2 ends every session running in it, which
    # is the user's call and nobody else's.
    reach = setup.hotkey_reach(facts)
    if reach["do"] == "restart":
        print(f"\n{reach['detail']}.\n  restart iTerm2 once to fix it"
              " - `ccwho save` first, so `ccwho restore --open` can bring your"
              " sessions back.")

    # An installed hotkey is left alone: a second run must not take the key away
    # and ask you to press it again. Naming a key is how you change your mind.
    # With iTerm2 not in use there is none to add (D14): the list above said so
    asked_for_a_key = "--hotkey" in argv
    unused = setup.ITERM2_UNUSED.get(facts.get("iterm_use", "in use"))
    no_hotkey = "--no-hotkey" in argv or unused is not None
    if no_hotkey:
        if unused and asked_for_a_key:
            print("no hotkey added: " + unused.removeprefix("not used: "))
    elif facts["hotkey_installed"]:
        # Already exactly what we would write - including the key asked for,
        # because hotkey_current compares the whole profile. Rewriting it would
        # take the hotkey away and give it back for nothing.
        print(f"hotkey {setup.HOTKEYS[hotkey]['label']} was already installed")
    elif setup.hotkey_installed(home, hotkey) and not asked_for_a_key:
        # The key itself is unchanged and already proved: only the profile's
        # settings moved on. Rewrite it, and do not make anyone press anything.
        install_hotkey(home, hotkey, prove=False, iterm_ok=facts.get("iterm_ok"),
                       iterm_why=facts.get("iterm_why"))
    else:
        rc = install_hotkey(home, hotkey, prove=not yes and facts.get("iterm_ok"),
                            iterm_ok=facts.get("iterm_ok"), iterm_why=facts.get("iterm_why"))
        if rc:
            return 1
    # "nothing to do" only when nothing was - no step, no settings file - and
    # nothing is left but the hotkey this run was not to add
    if (no_hotkey and not did and not wrote and not (todo - {"hotkey"})
            and not (unused and asked_for_a_key)):
        print("already set up - nothing to do.")

    if "--no-list" in argv:
        return 0
    if "uv" in todo:
        return 0            # the install worked; only the list cannot open yet
    return run_ui()


def install_handler():
    """The AppleScript applet that makes ccwho:// links work. The script is the
    installer; running it is not reimplemented here."""
    script = os.path.join(repo_dir(), "install-handler.sh")
    env = dict(os.environ, CCWHO_BIN=ccwho_bin())
    done = subprocess.run([shutil.which("bash") or "/bin/bash", script],
                          env=env, capture_output=True, text=True)
    return done.returncode


def autosave_plist_path(home):
    return os.path.join(home, "Library", "LaunchAgents",
                        setup.PLIST_LABEL + ".plist")


def read_text(path):
    """A file's contents, or "" - never an exception. Every caller here is
    asking "what is installed", and "nothing readable" is a fine answer."""
    try:
        with open(path) as fh:
            return fh.read()
    except OSError:
        return ""


def handler_script():
    """The applet's own source, so we can see which ccwho it calls."""
    for app in setup.handler_candidates():
        scpt = os.path.join(app, "Contents", "Resources", "Scripts", "main.scpt")
        if os.path.exists(scpt):
            done = subprocess.run(["osadecompile", scpt],
                                  capture_output=True, text=True)
            return done.stdout if done.returncode == 0 else ""
    return ""


# macOS always has this one, and nothing an unrelated `pyenv uninstall` or
# `brew upgrade` does can take it away. ccwho is stdlib only, so it runs there.
SYSTEM_PYTHON = "/usr/bin/python3"


def job_python():
    """The interpreter to write into a job that runs unattended for years."""
    return SYSTEM_PYTHON if os.path.exists(SYSTEM_PYTHON) else sys.executable


def render_autosave(home):
    """The job this machine should be running. None when the template is gone."""
    template = read_text(os.path.join(repo_dir(), setup.PLIST_TEMPLATE_NAME))
    if not template:
        return None
    return setup.render_plist(template, home=home, ccwho=ccwho_bin(),
                              claude=engine.find_tool("claude"),
                              python=job_python())


def install_autosave(home):
    """Render the job for THIS machine, check it, then replace the loaded one.

    Order matters: the text is validated BEFORE the working job is taken out,
    and the previous plist is kept so a refused bootstrap can be undone. The
    failure being designed against is a machine left with no autosave at all.
    """
    body = render_autosave(home)
    if body is None:
        print("ccwho setup: cannot read the autosave template beside ccwho.py",
              file=sys.stderr)
        return 1
    claude = engine.find_tool("claude")
    problems = setup.plist_problems(body, home=home, claude=claude)
    if problems:
        print("ccwho setup: the autosave job was not installed:", file=sys.stderr)
        for p in problems:
            print(f"  {p}", file=sys.stderr)
        return 1                      # nothing written: no half-installed job

    path = autosave_plist_path(home)
    before = read_text(path)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_atomic(path, body)
    except OSError as exc:
        print(f"ccwho setup: cannot write {path}: {exc}", file=sys.stderr)
        return 1

    # bootstrap over a loaded job fails, so take it out first. A bootout that
    # finds nothing loaded is not an error here.
    target = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{target}/{setup.PLIST_LABEL}"],
                   capture_output=True, text=True)
    done = subprocess.run(["launchctl", "bootstrap", target, path],
                          capture_output=True, text=True)
    if done.returncode:
        print(f"ccwho setup: launchctl refused the job: "
              f"{(done.stderr or '').strip()}", file=sys.stderr)
        if before:
            # Put back the one that was working and load it again, or this
            # leaves the machine with no autosave at all.
            try:
                write_atomic(path, before)
            except OSError:
                pass
            back = subprocess.run(["launchctl", "bootstrap", target, path],
                                  capture_output=True, text=True)
            print("ccwho setup: the previous autosave job is "
                  + ("loaded again" if back.returncode == 0
                     else "back on disk but would not load - run it yourself:"
                          f" launchctl bootstrap {target} {path}"),
                  file=sys.stderr)
        return 1
    return 0


def write_atomic(path, text, mode=None):
    """Temp + replace. A crash half way through must not leave half a file, and
    must never lose the one that was there. With `mode`, the temp file has it
    from the start: a private file is never readable for a moment. The temp
    is a dotfile: iTerm2 reads every other file in DynamicProfiles, and a
    second copy of our profile there stops it on a "same Guid" alert."""
    folder, name = os.path.split(path)
    tmp = os.path.join(folder, f".{name}.{os.getpid()}.tmp")
    try:
        if mode is None:
            fh = open(tmp, "w", encoding="utf-8")
        else:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
            try:
                os.fchmod(fd, mode)   # a leftover temp file keeps its old mode
                fh = os.fdopen(fd, "w", encoding="utf-8")
            except BaseException:
                os.close(fd)
                raise
        with fh:
            fh.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# iTerm2 registers a hotkey when a profile APPEARS. Measured: editing the
# profile in place left it firing on the OLD key - the file said key code 44
# while iTerm2 still had 13 - so a changed key means taking the profile away,
# letting iTerm2 notice, and putting it back.
PROFILE_RELOAD_PAUSE = 1.5


def install_hotkey(home, hotkey, prove=True, iterm_ok=True, deadline=30.0, iterm_why=None):
    """Write the iTerm2 profile, and - when there is an iTerm2 to ask - make the
    user press the key before calling it done.

    A profile that was written is not a hotkey that works: another app can own
    the key already. So the profile runs a one-shot command carrying a nonce,
    and this waits to see that nonce land. If it never does, whatever was on
    this machine before goes back, and the user is told which key to try next.
    """
    key = setup.HOTKEYS[hotkey]
    path = setup.profile_path(home)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    before = None
    if os.path.exists(path):
        with open(path) as fh:
            before = fh.read()
    size = setup.window_size(before)    # what q left; read before a new key removes it

    def key_of(text):
        for p in setup.profiles_in(text):       # any shape: it is iTerm2's folder
            if p.get("Guid") == setup.PROFILE_GUID:
                return p.get("HotKey Key Code")
        return None

    if before and key_of(before) not in (None, setup.HOTKEYS[hotkey]["code"]):
        # A different key is registered. Editing the profile does not move it:
        # the profile has to go away and come back.
        try:
            os.remove(path)
        except OSError:
            pass
        time.sleep(PROFILE_RELOAD_PAUSE)
        before = None           # it is gone; there is nothing to put back

    def write(doc):
        # Ours is one profile in a file that may hold others. Replace the entry
        # with our Guid and keep every other one exactly as it was.
        keep = [p for p in setup.profile_entries(before)
                if not (isinstance(p, dict) and p.get("Guid") == setup.PROFILE_GUID)]
        ours = [dict(p, **size) for p in doc["Profiles"]]
        write_atomic(path, json.dumps({"Profiles": keep + ours}, indent=2))

    plain = setup.hotkey_profile(setup.window_command(ccwho_bin()),
                                 hotkey=hotkey)
    if not prove:
        write(plain)
        print(f"hotkey {key['label']} installed"
              f" ({key['label']} no longer types {key['instead_of']})")
        if iterm_ok is None and iterm_why == "no-table":
            print("could not read the process list (ps) to find iTerm2 - press "
                  + key['label'] + " to try it")
        elif iterm_ok is None:
            print("iTerm2 is not answering Apple Events - restart iTerm2, then press "
                  + key['label'])
        elif not iterm_ok:
            print("start iTerm2, then press " + key['label'])
        return 0

    nonce = setup.new_nonce()
    write(setup.hotkey_profile(setup.proof_command(ccwho_bin(), nonce),
                               hotkey=hotkey))
    print(f"press {key['label']} now - it should open the list."
          f"  ({key['label']} no longer types {key['instead_of']})")
    if setup.wait_for_proof(ccwho_dir(), nonce, deadline=deadline):
        write(plain)               # the nonce was a test, not the hotkey's job
        print(f"{key['label']} works.")
        return 0

    if before is None:
        os.remove(path)
    else:
        write_atomic(path, before)
    print(f"{key['label']} did not reach ccwho - something else may own that key."
          f"\nthe hotkey was left as it was. Try another: "
          + " or ".join(f"ccwho setup --hotkey {k}"
                        for k in setup.HOTKEYS if k != hotkey))
    return 1                # setup did not do what it said it would do

def index_path():
    return os.path.join(ccwho_dir(), "index.jsonl")


def fresh_index(quiet=False):
    """The index of every session on disk, brought up to date.

    Cold: ~11s over 1,402 transcripts, once. Warm: 0.03s, because only the bytes
    appended since last time are read. The first build says what it is doing -
    eleven silent seconds reads as a hang.
    """
    idx = index.load(index_path())
    paths = index.transcripts()
    if not idx and not quiet:
        print(f"indexing {len(paths)} sessions (first run only)...", file=sys.stderr)
    fresh = index.update(idx, paths)
    if fresh != idx:
        index.save(fresh, index_path())
    return fresh


def matches(query, rows, everything=False):
    """Every session matching, live ones as live rows and the rest as ended ones.

    Two sources with different strengths: the live table knows what is running,
    the index knows what each session was ABOUT (including recaps from the middle
    of a long transcript) and matches word by word rather than as one phrase. A
    session found through the index that is running is still running - reporting
    it as ended because of where the match came from is a lie about the world.
    """
    # a parked terminal (ctrl+b) has no row: the job it shows answers for it
    by_id = {sid: r for r in rows for sid in engine.answers_for(r)}
    hits = list(engine.match_rows(rows, query))
    seen = {sid for r in hits for sid in engine.answers_for(r)}
    now = engine.now_iso()
    ended = []
    for entry in index.search(fresh_index(), query, live_ids=set(by_id),
                              everything=everything):
        sid = entry.get("sessionId")
        if sid in seen:
            continue
        seen.add(sid)
        if sid in by_id:
            if by_id[sid] not in hits:
                hits.append(by_id[sid])      # running, found by what it is about
        else:
            ended.append(engine.ended_row(entry, now))
    hits.sort(key=engine.sort_key)
    return hits, ended


LS_FLAGS = ("--all", "--needs-you", "--json", "--named", "--no-color", "--no-links")
LS_USAGE = ("usage: ccwho ls [words] [--all] [--needs-you] [--json] [--named] [--no-color]"
            " [--no-links]")


def _stored_lines():
    """The directory's lines - each role's purpose, each session's `now` - as
    ccwho_directory.read_all gives them; none when they cannot be read."""
    try:
        return directory.read_all(engine.directory_dir())
    except Exception:             # noqa: BLE001 - a listing never dies of its notes
        return {"purpose": {}, "now": {}}


def _ls_named(rows, fleet, status, words):
    """`ccwho ls --named`: who is there to ask and what each is for - the named
    roles first, each with its purpose, then the other sessions (it was
    `ccwho directory`, D10). Every word in a line's name, purpose, now or title.
    A role not seen is called not running only when the scan read every source."""
    hole = not_read_whole(status)
    everyone = directory.merge(rows, _stored_lines(), engine.session_handle,
                               me=engine.agent_id(os.environ), complete=not hole,
                               hidden=(fleet.get("parked_sessions") or [])
                               if isinstance(fleet, dict) else [])
    got = directory.matching(everyone, words)
    if words and not got["named"] and not got["others"]:
        print(f"ccwho ls: {directory.no_match(everyone, words)}", file=sys.stderr)
        return 4 if hole else 1
    print(directory.render(got))
    return _ls_hole(hole)


def ls(argv):
    """The table - the only one: `ccwho` with options, or piped, is this. With
    words, the sessions that match - including ended ones. --needs-you: the
    sessions the live list puts on top (engine.needs_you; like the table, Claude
    Code sessions only - no Codex thread). --json: the rows as records
    (engine.session_record), for a script or an agent, and the open Codex
    threads after them; with words, the ended ones too, marked "ended"."""
    bad = [a for a in argv if a.startswith("-") and a not in LS_FLAGS]
    if bad:
        print(f"ccwho ls: unknown option(s): {' '.join(bad)}", file=sys.stderr)
        print(LS_USAGE, file=sys.stderr)
        return 2
    query = " ".join(a for a in argv if not a.startswith("-"))
    cannot = [f for f in ("--needs-you", "--all") if f in argv]
    if "--named" in argv and "--json" not in argv and cannot:
        print(f"ccwho ls: --named lists every session: it takes no {cannot[0]}", file=sys.stderr)
        print(LS_USAGE, file=sys.stderr)
        return 2
    color = sys.stdout.isatty() and "NO_COLOR" not in os.environ and "--no-color" not in argv
    # links on a terminal unless refused: one that cannot render OSC 8 shows
    # the label anyway, so the downside is nil
    links = sys.stdout.isatty() and "--no-links" not in argv
    status = {}
    rows, fleet = scan(cache={}, status=status, samples=0)     # saved verdicts (D18)
    if "--named" in argv and "--json" not in argv:
        return _ls_named(rows, fleet, status, [a for a in argv if not a.startswith("-")])
    snap = with_usage(rows, fleet, record=False)["usage"] if "--json" in argv else None
    hole = not_read_whole(status)
    needs_you = "--needs-you" in argv
    # the open Codex threads: records in --json (D9) - never rows, which save,
    # open, stop and kill read (R1). --needs-you, as the table: Claude Code only
    codex = engine.codex_rows(fleet) if "--json" in argv and not needs_you else []
    # the named roles no session runs under: records too (D10), as Codex's
    stored = _stored_lines() if "--json" in argv else {"purpose": {}, "now": {}}
    me = engine.agent_id(os.environ)
    roles = (engine.role_records(rows, fleet, stored, sure=not hole, snap=snap,
                                 now_lines=stored["now"], me=me)
             if "--json" in argv and not needs_you else [])
    # a caller with a record of its own (a role whose terminal parked a job)
    # is that record alone - not also the job's row, which answers for it
    row_me = None if me and any(r.get("sessionId") == me for r in roles) else me
    # threads not read: exit 4 and say so - but `hole` stays Claude's own: an
    # unseen Claude session is no less ended for it (sure=, below)
    listed = ", and ".join(h for h in (
        hole, "the Codex threads could not be read"
        if "--json" in argv and not needs_you and codex_unread(fleet) else "") if h)
    # words first, over every row: the index tells a running session from an
    # ended one by the rows it is given
    # one of a session's own names lists that session (D12): its id, its name,
    # its tty - as `show` takes it. A word that names two lists the two
    named = [[r for r, _ in engine.named_by(got, query)] for got in (rows, codex, roles)]
    if query and any(named):
        (live, codex, roles), ended = named, []
    elif query:
        live, ended = matches(query, rows, everything="--all" in argv)
        codex = engine.match_rows(codex, query)     # by the words a row is found by
        # and a role by what it is for, as `ls --named` finds it: a listing
        # only - kill and open never read a purpose
        live += [r for r in engine.match_purpose(rows, query) if r not in live]
        live.sort(key=engine.sort_key)
        roles = engine.match_rows(roles, query) + [
            r for r in engine.match_purpose(roles, query)
            if r not in engine.match_rows(roles, query)]
    else:
        live, ended = rows, []
    if query and not live and not ended and not codex and not roles:
        if listed:
            print(f"ccwho ls: no session matches {query!r} - {listed}, so it may be running;"
                  " rerun", file=sys.stderr)
            return 4
        print(f"ccwho ls: no session matches {query!r}", file=sys.stderr)
        return 1
    running = len(live)
    if needs_you:
        live, ended = engine.needs_you(live), []     # an ended session needs nothing of you
    if "--json" in argv:
        # which account each row spends (snap, above): configDir cannot say it
        # - a setup-token session runs in the default dir, as "" (a script read
        # that as the default account). Rows, not a person: records nothing
        mine = dict(now_lines=stored["now"], me=row_me)
        print(json.dumps([engine.session_record(r, snap, **mine) for r in live + codex] + roles
                         + [engine.session_record(e, snap, ended=True, sure=not hole, **mine)
                            for e in ended], indent=2))
        return _ls_hole(listed)
    if needs_you and not live and (query or running):
        # not "no sessions found", nor "no session matches": an agent that
        # polls this would read that nothing runs
        # and "Claude Code": a Codex thread can be asking in the list
        print(f"no {'matching ' if query else ''}Claude Code session needs you"
              f" ({running} running)")
        return _ls_hole(hole)
    if live or not query:
        # the fleet too: without it the table lost its ports, its usage and its
        # account tags. A part of the table (words, --needs-you) records no usage
        sys.stdout.write(engine.render(live, with_usage(live, fleet,
                                                        record=not query and not needs_you),
                                       color=color, links=links))
    if ended:
        print(f"\n{DIM if color else ''}ended sessions{RESET if color else ''}")
        for r in ended[:10]:
            print(f"  {engine.brief.short_id(r['sessionId']):<6} {r['project'][:12]:<12}"
                  f" {engine.truncate(r['title'] or r['topic'], 44):<44}"
                  f" ended {r['since']} ago")
    return _ls_hole(hole)


def codex_unread(fleet):
    """The scan looked for open Codex threads and could not read them."""
    return isinstance(fleet, dict) and "codex_threads" in fleet and fleet["codex_threads"] is None


def _ls_hole(hole, cmd="ls"):
    """A listing's exit: 4 and a line naming the source when the scan had a
    hole (D14) - `cmd`, the command that lists."""
    if not hole:
        return 0
    print(f"ccwho {cmd}: {hole} - the list may miss sessions; rerun", file=sys.stderr)
    return 4


PURPOSE_USAGE = ('usage: ccwho purpose [TEXT]                what this named session is for\n'
                 '       ccwho purpose --session NAME [TEXT]  the same, for a person (a role need not be running)\n'
                 '       no TEXT prints it; "" removes it')
NOW_USAGE = ('usage: ccwho now [TEXT]   what this session works on, for other sessions to read\n'
             '       no TEXT prints it; "" removes it. It runs from inside a session.')
DIRECTORY_USAGE = "usage: ccwho directory   gone: ccwho ls --named (text), ccwho ls --json"


def _save_line(cmd, kind, key, label, words):
    """Print, set or remove one line of the directory: no words print it, and text
    that comes to nothing removes it. The exit code."""
    folder, label = engine.directory_dir(), directory.clean(label)
    if not words:
        got = directory.read_one(folder, kind, key)
        print(f"{label}: {got['text']}" if got
              else f"{label}: no {'purpose' if kind == 'purpose' else 'line'} yet")
        return 0
    wanted = " ".join(" ".join(words).split())
    text = directory.clean(wanted)
    path = directory.path_of(folder, kind, key)
    try:
        if not text:
            with contextlib.suppress(FileNotFoundError):
                os.remove(path)
            print(f"{label}: removed")
            return 0
        os.makedirs(folder, exist_ok=True)
        write_atomic(path, directory.entry_text(key, text, time.time()))
    except OSError as e:
        print(f"ccwho {cmd}: not saved: {e}", file=sys.stderr)
        return 1
    print(f"{label}: {text}")
    if len(wanted) > directory.MAX_TEXT:
        print(f"(cut to {directory.MAX_TEXT} characters)")
    return 0


def purpose_cli(argv):
    """What a role is for, kept by the name you gave it. An agent sets its own
    session only - as `ccwho kill` takes its own session's work only - and a person
    says which. A derived name changes at the next resume, so it cannot hold one."""
    words = list(argv)
    session = _arg(argv, "--session", None)
    if session is not None:
        at = words.index("--session")
        del words[at:at + 2]
    mine = engine.agent_id(os.environ)
    if mine is not None and session is not None:
        print("ccwho purpose: from inside a session you set your own session only,"
              " so no --session here", file=sys.stderr)
        return 2
    if mine is None and session is None:
        print("ccwho purpose: say which session: --session NAME", file=sys.stderr)
        print(PURPOSE_USAGE, file=sys.stderr)
        return 2
    try:
        rows, _ = engine.live_file_sessions()
    except Exception as e:          # noqa: BLE001 - whatever it was, nothing is written on a guess
        print(f"ccwho purpose: could not read the session files: {type(e).__name__}", file=sys.stderr)
        return 1
    if mine is not None:
        row = next((r for r in rows if r.get("sessionId") == mine), None)
        if row is None:
            print("ccwho purpose: this session is not in the session files", file=sys.stderr)
            return 1
        found, session = [row], row.get("name") or ""
    else:
        found = [r for r in rows if r.get("name") == session]
    if found and not any(r.get("nameSource") == "user" for r in found):
        print("ccwho purpose: this session has no name you gave it. Name it first: /name coo",
              file=sys.stderr)
        return 2
    return _save_line("purpose", "purpose", session, session, words)


def now_cli(argv):
    """What this session works on, kept by its session id, so it goes at /clear. It
    reads no rows: each session runs it at each new job."""
    mine = engine.agent_id(os.environ)
    if mine is None:
        print("ccwho now: this runs from inside a session, for that session", file=sys.stderr)
        return 2
    rc = _save_line("now", "now", mine, "now", list(argv))
    if rc == 0 and argv:
        directory.prune_now(engine.directory_dir(), time.time())
    return rc


DIRECTORY_GONE = ("ccwho directory is gone: use `ccwho ls --named` (text) or `ccwho ls --json`"
                  " - your own session's record: `ccwho show --json`")


def directory_cli(argv):
    """`ccwho directory` was the list of who is there to ask: `ls --named` and
    `ls --json` have it now (D10). A session that loaded the old skill text is
    told where it went - exit 2, and no scan."""
    print(DIRECTORY_GONE, file=sys.stderr)
    return 2


def doctor(argv):
    """What is installed, what drifted, and what to run about it.

    Read-only by design. The failure this exists for - iTerm2's own status hook
    vanishing from settings.json - was silent for weeks, and a tool that repairs
    another tool's config without asking is how that happened in the first place.
    """
    facts = setup.gather(ccwho_dir=ccwho_dir())
    facts.update(usage_facts(), starts=starts_facts(ask_rex=True))
    checks = setup.doctor_checks(facts)
    if "--json" in argv:
        print(json.dumps({"ok": setup.doctor_verdict(checks) == 0,
                          "checks": checks}, indent=2))
        return setup.doctor_verdict(checks)
    color = sys.stdout.isatty() and "NO_COLOR" not in os.environ and "--no-color" not in argv
    for c in checks:
        mark = "ok  " if c["ok"] else "BAD "
        if color:
            mark = ("\033[32mok  \033[0m" if c["ok"] else "\033[33;1mBAD \033[0m")
        print(f"{mark}{c['name']:<20} {c['detail']}")
        if c["fix"]:
            print(f"    {DIM}fix:{RESET} {c['fix']}" if color else f"    fix: {c['fix']}")
    rc = setup.doctor_verdict(checks)
    print("\neverything ccwho depends on is in place." if rc == 0
          else "\nrun the fixes above, then `ccwho doctor` again.")
    return rc


# Drift happens over weeks, not seconds, and each check is a subprocess. A list
# that re-ran them every scan would spend more time diagnosing than listing.
DOCTOR_TTL = 300.0
# Not on the list's line: iTerm2's own Claude Code hook is not ccwho's, and
# ccwho does not depend on it (setup.cc_status_hook). Without iTerm2's
# integration it would be the line for good, over every fault after it.
# `ccwho doctor` still names it.
# Nor a history without times: the accounts are still checked without it.
LIST_LEAVES_OUT = ("iTerm2 status hook", "start words")


def doctor_banner_cached(state, now=None):
    """One line for the live list's warning line when something drifted, at most every
    DOCTOR_TTL. Empty when everything ccwho needs is in place. A line may lag
    by up to DOCTOR_TTL - a prompt answered, a permission given: the next look
    says so."""
    now = time.time() if now is None else now
    ts, line = state.get("_doctor", (None, ""))
    # a clock set back makes the last look "later than now": look again
    if ts is None or not 0 <= now - ts < DOCTOR_TTL:
        # taken before the checks run: checks that fail are not run again on
        # every scan, and the last answer stands until they are
        state["_doctor"] = (now, line)
        # no probe that shows a macOS dialog: nobody asked the list for one
        facts = setup.gather(ccwho_dir=ccwho_dir(), prompts=False)
        # nor Secure Input: the list reads it on every scan (its own line), and
        # this copy would say it twice, and up to DOCTOR_TTL after it was let go
        facts["secure_input"] = None
        facts.update(usage_facts(now), starts=starts_facts())
        line = setup.doctor_banner([c for c in setup.doctor_checks(facts)
                                    if c["name"] not in LIST_LEAVES_OUT])
        state["_doctor"] = (now, line)
    return line


KEEP_LOG_LINES = int(os.environ.get("CCWHO_KEEP_LOG_LINES", "1000"))
LOG_TRIM_EVERY = 86400.0        # once a day: 96 runs a day need not each rewrite it


def autosave_log():
    """Where the launchd job's stdout lands. Nothing else writes here."""
    return os.path.join(ccwho_dir(), "autosave.log")


def log_trim_marker():
    return os.path.join(ccwho_dir(), ".log-trimmed")


def trim_log(path, keep=KEEP_LOG_LINES):
    """Keep the newest `keep` lines. Bounded the same way the manifests are.

    keep<=0 bounds NOTHING, exactly as prune_manifests does - fail safe, never
    "empty it". The rewrite is a temp + os.replace, so a log read while this runs
    is either the old file or the new one and never a half of each.
    """
    if keep <= 0:
        return
    try:
        with open(path) as fh:
            lines = fh.readlines()
    except OSError:
        return                    # no log yet, or unreadable: nothing to bound
    if len(lines) <= keep:
        return
    tmp = path + ".tmp"
    try:
        with open(tmp, "w") as fh:
            fh.writelines(lines[-keep:])
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def maybe_trim_log(keep=KEEP_LOG_LINES):
    """Trim at most once a day. True when this call did the pass.

    Runs AFTER the save that wrote to the log, never before: os.replace leaves the
    caller's already-open stdout pointing at the replaced inode, so anything still
    to be printed would go nowhere.
    """
    marker = log_trim_marker()
    try:
        last = os.path.getmtime(marker)
    except OSError:
        last = None
    if not should_autosave(last, time.time(), LOG_TRIM_EVERY):
        return False
    trim_log(autosave_log(), keep=keep)
    try:
        os.makedirs(ccwho_dir(), exist_ok=True)
        with open(marker, "w") as fh:
            fh.write("")
    except OSError:
        pass                      # housekeeping never fails the run it follows
    return True


def manifest_names():
    """Saved manifests, oldest first. Missing directory reads as none, never raises."""
    try:
        return sorted(n for n in os.listdir(restore_dir())
                      if engine._MANIFEST_NAME.match(n))
    except OSError:
        return []


def known_entries():
    """Every session any saved manifest remembers, the newest record of each winning.

    Not just the newest manifest: a link is clicked from whatever list is on
    screen, and the point of keeping 20 is that you read the older ones. A later
    record wins because it holds the cwd that is still true. Unreadable files are
    skipped, never raised - a click must not fail at the user.
    """
    seen, d = {}, restore_dir()
    for n in reversed(manifest_names()):
        try:
            with open(os.path.join(d, n)) as fh:
                man = json.load(fh)
        except (OSError, ValueError, RecursionError):
            continue
        for e_ in engine.saved_entries(man):
            sid = e_.get("sessionId")
            # text only: a damaged id would stop `open` for every session
            if isinstance(sid, str) and sid and sid not in seen:
                seen[sid] = e_
    return list(seen.values())


LAUNCH_CLAIM_SECONDS = 90.0       # long enough for a session to appear in the feed
# An unresolved launch dated further ahead than this was written while the
# clock ran fast: _dated dates it now, and a scan that sees it running turns
# it into a sighting (_see). Records stamped in this boot are read on the
# clock now (_read_claim) - a step since moves none of them.
CLOCK_STEP_SECONDS = 3600.0
# A sighting or launch dated further ahead than this is none ccwho wrote. One
# dated less far ahead was written before the clock was set back: it keeps
# its times, and holds until the clock catches up - never re-dated, which
# would let a decision older than it through. Nor is any record - an
# unresolved launch too - stamped in this boot with a monotonic time or an
# uptime this far ahead of those clocks, which never step (_read_claim).
FAR_FUTURE_SECONDS = 86400.0
SIGHTING_SECONDS = 600.0          # longer than any caller takes from its scan to its claim
# A decision given on the wall clock alone (no decided_mono - no caller in
# use) stamped later than now by more than this was made before the clock
# was set back: refused. A small step (a time sync's) is let pass.
CLOCK_SLACK_SECONDS = 1.0


def _pid_alive(pid):
    """Is there a process with this pid? Only "no such process" (ESRCH) says
    it is gone: one of another user's (EPERM) is there, and a probe refused
    for another reason (a sandbox's) tells nothing - it holds, and the table
    decides (_app_holds). What is no pid (_read_claim's rule) is no
    process."""
    if type(pid) is not int or not 0 < pid < 2 ** 31:
        return False
    try:
        os.kill(pid, 0)
    except OSError as ex:
        return ex.errno != errno.ESRCH
    return True


_boot_id = engine.terms.boot_id
_above_std = engine.terms.above_std          # bound at import: the list reloads the engine, never ccwho


def _mono():
    """Seconds on this boot's monotonic clock: the same in every process, and
    counting sleep - never set back, nor forward, as the wall clock can be."""
    return time.clock_gettime(time.CLOCK_MONOTONIC)


def _uptime():
    """Seconds this boot has been awake: the same in every process; sleep does
    not count."""
    return time.clock_gettime(time.CLOCK_UPTIME_RAW)


def _now():
    """The wall clock now, on this judgement's reading of it (_skew): inside
    a claims-lock section, the one taken when the lock was had - every
    record read there is put on it (_read_claim), so a step while the section
    runs moves nothing it writes, reads or compares; outside one, the wall
    clock."""
    return _mono() + _skew()


def _clock_now():
    """(the wall clock now - _now() -, "clock": [boot, monotonic, uptime])
    read at one instant - the boot id first, its first call is slow. What a
    record whose time is "now" is written with, in the lock it is written
    under (_mark, _take, _see, _dated): a step or a sleep while its writer
    waited for the lock, or while it holds it, can then neither age it nor
    date it back or ahead."""
    boot = _boot_id()
    mono, up = _mono(), _uptime()
    return mono + _skew(), [boot, mono, up]


def _stamped(record):
    """The record with its "clock": [boot, monotonic, uptime] at its main time
    - a sighting's until, else its since - kept when it has one. By it a
    reader puts the record's times on the wall clock it reads by (_read_claim)
    and ages it by time awake (_age): a clock set back or forward since, or a
    sleep, moves neither its order against a decision nor its hold."""
    if "clock" in record:
        return record
    # one written with a time of its own (a test's; an older record): its
    # clocks as far back as that time is from the wall clock now
    wall, (boot, mono, up) = _clock_now()
    ago = wall - float(record["until"] if record.get("seen") is True else record["since"])
    return dict(record, clock=[boot, mono - ago, up - ago])


def _skew():
    """The wall clock less the monotonic one: what turns a monotonic time into
    a wall clock time now. One reading for a whole locked judgement
    (_claims_locked): a decision and the records it is judged against are
    put on the same clock, whatever the wall clock does meanwhile - and so
    is "now" (_now, _clock_now). What a section hands to the next is on the
    monotonic clock (_take, _tables)."""
    frozen = _LOCAL.__dict__.get("skew")
    return frozen if frozen is not None else time.time() - _mono()


def _this_boot(rec):
    """The record's clock, when it was stamped in this boot - else None."""
    c = rec.get("clock")
    return c if c is not None and c[0] is not None and c[0] == _boot_id() else None


def _age(rec, now, lead=None):
    """Seconds since a claim's since, awake - by uptime in the boot it was
    made in (a Mac asleep does not age a launch whose sessions start only
    when it wakes; no wall clock step moves it), else by the wall clock.
    `lead`: how far a test's `now` runs ahead - none in use."""
    c = _this_boot(rec)
    if c is not None:
        return _uptime() + (lead or 0.0) - c[2]
    return now - float(rec["since"])


_LOCAL = threading.local()


def _unrecorded():
    """session id -> why this thread could not record a launch of it: what the
    claim dir or its lock said, why its send lock could not be had (removed
    or replaced as it was made: try again), or None (a write that failed).
    Written by claim_launch (its lock, or _take's write), by _mark (its lock)
    and by launch (_hold_send's refusal); a take that succeeds
    removes it. launch refuses a launch of any of them at once, and
    says why (_not_recorded)."""
    return _LOCAL.__dict__.setdefault("unrecorded", {})


def _said(ex):
    """An OSError in words: what, and the file."""
    if ex.strerror and ex.filename:
        return f"{ex.strerror}: {ex.filename}"
    return ex.strerror or str(ex)


def _tokens():
    """session id -> the token of the claim this thread's last claim_launch
    made on it. A claim is owned by the call that made it: not by its
    process or thread - an earlier launch of the same thread is not this
    one's to rewrite and send again."""
    return _LOCAL.__dict__.setdefault("tokens", {})


def _refusals():
    """session id -> why this thread's last claim_launch on it was refused,
    from the same locked read that refused it (why_held)."""
    return _LOCAL.__dict__.setdefault("refusals", {})


def _claim_path(session_id):
    return os.path.join(ccwho_dir(), "launching", f"{session_id}.json")


def _send_path(token):
    return os.path.join(ccwho_dir(), "launching", f"{token}.send")


def _claims_dir():
    """launching/, made if need be. It and the ccwho dir above it are this
    user's own, and no one else's to write in: another user could remove a
    send lock's file mid-send, or move launching/ away with every claim in
    it. One writable by others is made private - through the dir opened,
    never through a name that could have been swapped for a link since.
    launching/ itself is never a link (a root-run ccwho writes and removes
    files in it); the ccwho dir may be one of the user's own."""
    top = ccwho_dir()
    os.makedirs(top, mode=0o700, exist_ok=True)
    _own_private_dir(top, os.O_RDONLY)
    d = os.path.join(top, "launching")
    with contextlib.suppress(FileExistsError):
        os.mkdir(d, 0o700)
    _own_private_dir(d, os.O_RDONLY | os.O_NOFOLLOW)
    return d


def _own_private_dir(path, flags):
    try:
        fd = os.open(path, flags | os.O_DIRECTORY)
    except OSError as ex:
        if ex.errno in (errno.ELOOP, errno.ENOTDIR):
            raise OSError(f"{path} is a link, or no dir - it must be a dir of yours, not a link")
        raise
    try:
        st = os.fstat(fd)
        if st.st_uid != os.geteuid():
            raise OSError(f"{path} is not a dir of this user's own")
        if st.st_mode & 0o022:
            os.fchmod(fd, stat.S_IMODE(st.st_mode) & 0o700)
    finally:
        os.close(fd)


CLAIMS_LOCK_SECONDS = 5.0     # a launch waits this long for the claims lock,
GAVE_UP_SECONDS = 60.0        # and this long after one gave up, its thread tries once


@contextlib.contextmanager
def _claims_locked(wait=None):
    """One ccwho at a time reads, judges and rewrites claims: two that both
    judged a stale claim free both took it (a double click), and a sighting
    could remove a claim made again since it was read. Every scan and every
    launch takes it, so nothing slow - no ps, no send - runs under it. A
    holder can still be stopped (Ctrl-Z) inside: a scan does not wait
    (wait=0 - it releases what it saw next time); a launch waits
    CLAIMS_LOCK_SECONDS, and for GAVE_UP_SECONDS after one of its thread gave
    up, tries once - until one is had: the rest of a batch does not wait the
    whole time again, and a click a minute on waits in full. The
    lock file is this user's own, and its only name - not one another user
    made, or links to, while the dir was open to them. Raises OSError when the
    lock cannot be had."""
    launch = wait is None
    if launch:
        gave_up = _LOCAL.__dict__.get("lock_gave_up")
        wait = 0 if gave_up is not None and time.monotonic() - gave_up < GAVE_UP_SECONDS \
            else CLAIMS_LOCK_SECONDS
    path = os.path.join(_claims_dir(), ".lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:
            raise OSError(f"{path} is not a lock of this user's own - remove it")
        # its own wait, not the engine's: the list reloads the engine, never
        # this file - the guard's lock must not change under a running one
        end = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:     # another holds it
                if time.monotonic() >= end:
                    if launch and wait:
                        _LOCAL.lock_gave_up = time.monotonic()
                    raise BlockingIOError(errno.EWOULDBLOCK, "another ccwho holds the claims lock"
                                          " - a stopped job? (resume or quit it)")
                time.sleep(0.02)
            except OSError as ex:       # no other holder: no lock can be had here at all
                raise OSError(ex.errno, ex.strerror, path) from ex
        _LOCAL.lock_gave_up = None
        _LOCAL.skew = time.time() - _mono()     # one reading of the clocks for this judgement
        try:
            yield
        finally:
            _LOCAL.skew = None
    finally:
        os.close(fd)


# a send lock's name: what a claim may name, and nothing else
_SEND_TOKEN = re.compile(r"[0-9a-f]{32}")


def _hold_send():
    """A launch's send lock: a file of its own - a new name, made exclusively,
    never through a link - locked from before its claims are marked
    unresolved (naming it) until what the send did is recorded. "Being sent"
    is exactly that lock held (_sending): it dies with its holders - the
    launcher and the osascript it runs - and outlasts a launcher stopped
    mid-send (Ctrl-Z); no clock says how long a send may take. It is made
    new and locked before any claim names it - and refused when, locked, its
    name no longer names it (removed before the lock was had) - and others
    only probe it without waiting (_sending; the sweep, which removes it only
    when no one holds it): no removal of it can hide a send. Returns (token,
    fd); raises OSError when it cannot be made."""
    token = uuid.uuid4().hex
    path = os.path.join(_claims_dir(), f"{token}.send")
    fd = _above_std(os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            same = os.path.samestat(os.fstat(fd), os.lstat(path))
        except FileNotFoundError:
            same = False                        # removed before the lock was had
        if not same:
            raise OSError(errno.EAGAIN, "its send lock was removed or replaced as it was made"
                          " - try again", path)
    except OSError:
        os.close(fd)
        raise
    return token, fd


def _let_go_send(held):
    """The send is recorded: the lock is let go, and its file goes when no
    one holds it then (_sweep_send) - a process that inherited it and still
    runs keeps it named, and every claim naming it held; the sweep removes
    it once free."""
    token, fd = held
    with contextlib.suppress(OSError):
        os.close(fd)
    with contextlib.suppress(OSError, ValueError):
        _sweep_send(_send_path(token))


def _open_in_claims(path):
    """A file in the claim dir, opened for reading under the claims lock
    every scan and launch takes: never through a link, never blocking - a
    FIFO planted at the name does not hang ccwho. Raises ValueError when it
    is no regular file of this user's own (another user's, planted while the
    dir was open to them, is no claim ccwho wrote), OSError when it cannot be
    opened."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as ex:
        if ex.errno == errno.ELOOP:
            raise ValueError("a link")
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("not a file")
        if st.st_uid != os.geteuid():
            raise ValueError("not a file of this user's own")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _sending(rec):
    """Is the launch this claim names being sent - its send lock held? A lock
    file that is there and cannot be read, or is no file, holds: the guard
    fails closed. Gone: the send is over."""
    token = rec.get("send")
    if token is None:
        return False
    try:
        fd = _open_in_claims(_send_path(token))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        os.close(fd)
    return False


def _read_claim(session_id):
    """The record on disk. Raises FileNotFoundError when there is none - any
    other OSError is a file that is there and cannot be read, which callers
    hold - and ValueError when it is not one ccwho wrote: no dict, no time,
    times it never sets (not finite; an until before its since; a sighting
    ending, or any claim but an unresolved launch starting, more than
    FAR_FUTURE_SECONDS ahead of the clock; a stamp of this boot's - on any
    record - that far ahead of its clocks), a pid no process can have. Such
    a record would crash every scan, or hold a session for good, past a
    restart of its app and a reboot. A record stamped in this boot (_stamped)
    comes back with its times on the wall clock now (_now). An unresolved
    launch dated ahead of the wall clock - one not stamped in this boot - is
    kept: _dated judges it as of the moment it is first read. A link, a FIFO
    - no regular file - is no claim ccwho wrote either (_open_in_claims):
    never followed, never waited on."""
    with os.fdopen(_open_in_claims(_claim_path(session_id))) as fh:
        try:
            rec = json.load(fh)
        except RecursionError:
            raise ValueError("not a claim")
    try:
        if not isinstance(rec, dict) or any(type(rec.get(k, 0)) not in (int, float)
                                            for k in ("since", "until")) or "since" not in rec:
            raise ValueError("not a claim")
        since, until = float(rec["since"]), float(rec.get("until", 0))
    except OverflowError:
        raise ValueError("not a claim")
    clock = rec.get("clock")
    if clock is not None:
        try:
            if not (type(clock) is list and len(clock) == 3
                    and (clock[0] is None or type(clock[0]) is str)
                    and all(type(v) in (int, float) and math.isfinite(float(v)) for v in clock[1:])):
                raise ValueError("not a clock")
        except OverflowError:
            raise ValueError("not a clock")
    if _this_boot(rec) is not None and (float(clock[1]) > _mono() + FAR_FUTURE_SECONDS
                                        or float(clock[2]) > _uptime() + FAR_FUTURE_SECONDS):
        raise ValueError("a clock ahead of this boot's")    # it would never age
    if math.isfinite(since) and math.isfinite(until) and _this_boot(rec) is not None:
        # on the wall clock now: moved by any step the clock took since
        shift = (clock[1] + _skew()) - (until if rec.get("seen") is True else since)
        since, until = since + shift, until + shift
        rec["since"] = since
        if "until" in rec:
            rec["until"] = until
    far = _now() + FAR_FUTURE_SECONDS
    bad = ((rec.get("seen") is True and until > far)
           or ("until" in rec and until < since)
           or (since > far and rec.get("unresolved") is not True))
    if not (math.isfinite(since) and math.isfinite(until)) or bad:
        raise ValueError("not a claim ccwho wrote")
    pids = [rec.get("pid")]
    for field in ("app_pid", "iterm_pid"):      # iterm_pid: a record from before apps
        held = rec.get(field)
        pids += held if type(held) is list and held else [held]
    for pid in pids:
        if pid is not None and not (type(pid) is int and 0 < pid < 2 ** 31):
            raise ValueError("not a pid")
    if rec.get("app") is not None and not (type(rec["app"]) is str and _APP_KEY.fullmatch(rec["app"])):
        raise ValueError("not an app")
    send = rec.get("send")
    if send is not None and not (type(send) is str and _SEND_TOKEN.fullmatch(send)):
        raise ValueError("not a send lock")
    return rec


def _write_claim(session_id, record):
    """Written whole - a new temp file of its own (made exclusively, never
    through a link planted at its name), then renamed: a reader never sees it
    half done. The caller holds _claims_locked()."""
    path = _claim_path(session_id)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=f"{session_id}.json.",
                                   suffix=".tmp")
    except OSError:
        return False
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(_stamped(record), fh)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return False
    return True


def _dated(session_id, rec):
    """An unresolved launch is judged as of the moment it is first seen to be
    able to run no more than it already has, and saved so. One naming a send
    lock no one holds any more (its launcher died before it could record what
    the send did) is dated now - with every other claim of that send
    (_redate_send), so a batch of them takes one table after it, not one
    each; so is one dated more than a clock step ahead (written while the
    clock ran fast). Only a table taken after that can bind it or call its
    app gone - never one taken while it was being sent, before its
    osascript had started the app. A sighting or a launch keeps its times
    (FAR_FUTURE_SECONDS). The caller holds the lock."""
    at, clock = _clock_now()
    if rec.get("unresolved") is not True:
        return rec
    if rec.get("send") is not None and not _sending(rec):
        _redate_send(rec["send"], at, clock)
        rec = dict({k: v for k, v in rec.items() if k not in ("until", "send")}, since=at, clock=clock)
        _write_claim(session_id, rec)
    elif float(rec["since"]) > at + CLOCK_STEP_SECONDS:
        # a send still under way keeps its lock named: it holds by that
        rec = dict({k: v for k, v in rec.items() if k != "until"}, since=at, clock=clock)
        _write_claim(session_id, rec)
    return rec


def _redate_send(token, at, clock):
    """Every unresolved claim naming this send lock, dated `at` - its send is
    over. Under the lock."""
    try:
        entries = list(os.scandir(os.path.join(ccwho_dir(), "launching")))
    except OSError:
        return
    for e in entries:
        m = _CLAIM_FILE.fullmatch(e.name)
        if not m or m.group(2) != "json" or not engine._SESSION_ID.match(m.group(1)):
            continue
        try:
            rec = _read_claim(m.group(1))
        except (OSError, ValueError):
            continue
        if rec.get("unresolved") is True and rec.get("send") == token:
            _write_claim(m.group(1), dict({k: v for k, v in rec.items() if k not in ("until", "send")},
                                          since=at, clock=clock))


def _mine(session_id):
    """Is the claim on it the one this call's claim_launch made (_tokens)?"""
    token = _tokens().get(session_id)
    try:
        rec = _read_claim(session_id)
    except (OSError, ValueError):
        return False
    return token is not None and rec.get("owner") == token and rec.get("seen") is not True


def _theirs(session_id):
    """Is it held against this call - a sighting of the session running, or
    another ccwho's claim that holds (or may)? It cannot tell a record left
    in place by a write of ours that failed: launch refuses a launch
    in _unrecorded() before it asks."""
    try:
        rec = _read_claim(session_id)
        if rec.get("seen") is True:
            return True
        verdict = _held(rec, _now(), _pid_alive, None, None, None)
    except (OSError, ValueError, TypeError):
        return False
    return rec.get("owner") != _tokens().get(session_id) and (verdict is None or verdict[0])


def _mark(session_ids, record):
    """Rewrite our own claims on these sessions as `record`. False when one
    could not be written, or is not ours any more: a scan saw it running, or
    another ccwho took it over."""
    ok = True
    try:
        with _claims_locked():
            if record.get("since") is None:     # "now": read here, with its clocks
                wall, clock = _clock_now()
                record = dict(record, since=wall, clock=clock)
            for sid in session_ids:
                ok = _mine(sid) and _write_claim(sid, dict(record, sessionId=sid,
                                                           owner=_tokens()[sid])) and ok
    except OSError as ex:
        for sid in session_ids:
            _unrecorded()[sid] = _said(ex)      # launch refuses it, and says why
        return False
    return ok


def claim_unresolved(session_id, app_pid, now=None, send=None, *, app):
    """Mark our claim as a launch that may still run inside the terminal app
    it was sent to (`app`, its key) - a killed osascript does not cancel its
    event. Held while it is being sent (the send lock it names, `send`), then
    while that app runs - app_pid: None (not known yet: any copy of ours
    holds it), or the list of its copies of ours it may have reached, any of
    which holds it (_app_holds) - until the session is seen running. False
    when it could not be written, or the claim is not ours any more (_mark)."""
    record = {"pid": os.getpid(), "since": now, "unresolved": True,
              "app": app, "app_pid": app_pid, "boot": _boot_id()}
    return _mark([session_id], dict(record, send=send) if send else record)


def claim_launched(session_ids, cut_off=False, app=None):
    """The app (`app`, its key) ran the launch: held until the session is seen
    running, or for LAUNCH_CLAIM_SECONDS - a session takes a moment to appear
    in `claude agents`, and the ccwho a click started has exited by then.
    `cut_off`: the app quit during it - held the same time. The app is kept,
    so what a hold says names it (_claim_app)."""
    record = {"pid": os.getpid(), "since": None, "launched": True}      # dated in _mark
    if app:
        record["app"] = app
    return _mark(session_ids, dict(record, cut_off=True) if cut_off else record)


def _reason(rec, now, decided_at, lead=None):
    """Why a claim that holds holds, for the one who asked (why_held)."""
    since = float(rec["since"])
    if rec.get("seen") is True:
        return "newer", 0
    if rec.get("unresolved") is True:
        if not _sending(rec):
            return "unresolved", 0
        # its launcher gone, its osascript still holds the lock
        return ("starting", 0) if _pid_alive(rec.get("pid")) else ("sending", 0)
    if rec.get("launched") is True:
        left = math.ceil(LAUNCH_CLAIM_SECONDS - _age(rec, now, lead))
        if rec.get("cut_off") is True and left > 0:
            return "cut off", left
        if decided_at is not None and decided_at < since:
            return "newer", 0
    return "starting", 0


def why_held(session_id):
    """Why this thread's last claim_launch on it said no: (reason, seconds
    left), recorded by the read that said no (_refusals). "old list": decided
    on a scan older than any sighting kept (by the monotonic clock; a
    decision given on the wall clock alone also when stamped more than
    CLOCK_SLACK_SECONDS after it); "unreadable": a claim file there
    that cannot be read; "newer": launched or seen running after the list was
    read - it has changed; "unresolved": an earlier launch did not finish and
    may still run; "sending": its send lock is held by an osascript whose
    ccwho is gone; "cut off": its app quit during an earlier launch; else
    "starting" - a claim whose launcher is alive, an unresolved launch whose
    send lock is held by its live launcher, or a launch its app ran, held up
    to LAUNCH_CLAIM_SECONDS until seen running."""
    return _refusals().pop(session_id, ("starting", 0))


def drop_claims(session_ids):
    """None of the launch ran: let go of our own claims. By removing them -
    a rollback after a full disk must not need the space it lacks. It waits
    for the lock in full, whatever a wait before it gave up: a claim of a
    launch never sent, left behind, holds the session for nothing. With no
    claim of this call among them, it takes no lock."""
    if not any(sid in _tokens() for sid in session_ids):
        return
    with contextlib.suppress(OSError), _claims_locked(wait=CLAIMS_LOCK_SECONDS):
        for sid in session_ids:
            if _mine(sid):
                with contextlib.suppress(OSError):
                    os.remove(_claim_path(sid))


def release_claims(session_ids, seen_at, seen_mono=None):
    """Sessions seen running: whatever launched them is done - their claims go.
    Only claims older than the sighting: `claude agents` can take 30 s, and a
    claim made since may be a new launch of a session that has ended.

    A claim goes to a sighting, not to nothing: a ccwho that read "not
    running" before it, and decides only now, must not find the claim free
    (claim_launch's decided_at). Its `until` is when this scan ended: scans
    overlap, and one that started earlier may have read the session later
    than another's "not running". A sighting goes SIGHTING_SECONDS after its
    scan ended; a record no ccwho wrote goes at once. The sweep runs after:
    what this scan saw has its sighting by then. A claims lock that is busy
    defers both to the next scan. A start on the monotonic clock after now
    is none a scan gives (scan() reads it first): nothing is released or
    swept on it."""
    if seen_mono is not None and seen_mono > _mono():
        return
    d = os.path.join(ccwho_dir(), "launching")
    try:
        names = set(os.listdir(d))
    except OSError:
        return                                  # no claims at all
    sids = [sid for sid in session_ids
            if sid and engine._SESSION_ID.match(str(sid)) and f"{sid}.json" in names]
    if sids:
        try:
            with _claims_locked(wait=0):
                at = seen_at if seen_mono is None else seen_mono + _skew()   # the scan's start
                for sid in sids:
                    _see(sid, at)
        except OSError:
            return          # busy: no sightings, so no sweep either - next scan
    _sweep(d, seen_at, seen_mono)


def _see(sid, seen_at):
    """release_claims for one session seen running, under the lock: a claim
    older than the scan becomes a sighting (not written - a full disk - it
    stays, or an older decision would take the session); so does an
    unresolved launch dated further ahead than any clock step (written while
    the clock ran fast). Any other record dated after the scan stays as it
    is - one from before the clock was set back keeps refusing what is older
    than it. An old sighting, or a record no ccwho wrote, goes. A file there
    that cannot be read is dated by its own time; when not even that can be
    read, it stays."""
    path = _claim_path(sid)
    try:
        rec = _read_claim(sid)
    except ValueError:
        rec = None
    except FileNotFoundError:
        return
    except OSError:
        try:
            rec = {"since": os.lstat(path).st_mtime}
        except OSError:
            return
    if rec is None or (rec.get("seen") is True
                       and float(rec.get("until", rec["since"])) <= seen_at - SIGHTING_SECONDS):
        with contextlib.suppress(OSError):
            os.remove(path)
    elif rec.get("seen") is not True and (
            float(rec.get("since", 0)) < seen_at
            or (rec.get("unresolved") is True and float(rec["since"]) > _now() + CLOCK_STEP_SECONDS)):
        wall, clock = _clock_now()
        sighting = {"sessionId": sid, "seen": True, "since": seen_at, "until": max(seen_at, wall)}
        _write_claim(sid, dict(sighting, clock=clock) if sighting["until"] == wall else sighting)


# <session id>.json, its temp files, and a launch's send lock (<token>.send)
_CLAIM_FILE = re.compile(r"(.+)\.(json(?:\.\w+\.tmp)?|send)")


def _sweep(d, now, now_mono=None):
    """Remove what no scan will read again: sightings and claims past their
    time whose session is not seen any more - each such launch would leave a
    file for good, in a dir every scan lists. Once per SIGHTING_SECONDS, by a
    marker's time, across processes; only files that old are read (_recent).
    A time further ahead of the clock now than that - a marker or file
    written while the clock ran ahead, set right since - is none: the sweep
    runs, and judges the file by its own times. A launch
    that may still run stays - unless it cannot hold without a ps: made in
    another boot, or on a copy of its app that is gone. A send lock goes when no one
    holds it. Only files ccwho writes (_CLAIM_FILE: a session id's claim and
    its temp files, a send lock's token), only regular ones - never through
    a symlink; one entry it cannot read does not stop the rest."""
    if now_mono is not None and now_mono > _mono():
        return                          # a start after now is none a scan gives
    mark = os.path.join(d, ".swept")
    try:
        if _recent(os.stat(mark).st_mtime, now):
            return
    except OSError:
        pass
    with contextlib.suppress(OSError), _claims_locked(wait=0):
        if now_mono is not None:
            now = now_mono + _skew()                    # the scan's start, on the clock now
        with contextlib.suppress(OSError):
            _mark_swept(d, mark, now)
        for e in os.scandir(d):
            m = _CLAIM_FILE.fullmatch(e.name)
            ok = _SEND_TOKEN.fullmatch if m and m.group(2) == "send" else engine._SESSION_ID.match
            if not m or not ok(m.group(1)):
                continue                         # not a file ccwho writes
            try:
                st = e.stat(follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode) or _recent(st.st_mtime, now):
                    continue
                if m.group(2) == "send":
                    _sweep_send(e.path)
                    continue
                if m.group(2) == "json":
                    try:
                        rec = _read_claim(m.group(1))
                        # its own times, not its file's: a clock stepped
                        # forward ages a file it did not age
                        if float(rec.get("until", rec["since"])) > now - SIGHTING_SECONDS:
                            continue
                        # what the judge still holds - a launch held for its
                        # time awake too - or cannot tell about, stays
                        verdict = _held(rec, now, _pid_alive, None, None, None)
                        if verdict is None or verdict[0]:
                            continue
                    except ValueError:
                        pass                     # no claim ccwho wrote: goes too
                os.remove(e.path)                # a sighting, an old claim, a leftover
            except (OSError, ValueError):
                continue


def _recent(mtime, now):
    """Is a file's time one the sweep leaves: from SIGHTING_SECONDS before
    `now` - its scan's start - to SIGHTING_SECONDS past the clock NOW (_now),
    or past `now` when it is later (a start given on the wall clock alone,
    taken at its word - its marker is dated by it)? A scan can take longer
    than that (the Mac asleep while it ran): a file made since it started -
    a send lock not yet locked - is recent, never "ahead". Only one dated
    further ahead was written while the clock ran ahead, set right since."""
    return now - SIGHTING_SECONDS < mtime <= max(now, _now()) + SIGHTING_SECONDS


def _mark_swept(d, mark, now):
    """The sweep's marker, replaced - never opened (one left unopenable by a
    root-run ccwho does not stop it), never through a link planted at a
    name. A temp file that could not be put in place goes: every scan would
    leave one."""
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".swept.", suffix=".tmp")
    os.close(fd)
    try:
        os.utime(tmp, (now, now))
        os.replace(tmp, mark)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def _sweep_send(path):
    """A send lock's file goes when no one holds it - removed while THIS
    caller holds its flock, whatever its age: the sweep's (an old one), and
    _let_go_send's (the launch's own, right after it let go). One held, or
    that cannot be opened as a regular file of ours, stays."""
    fd = _open_in_claims(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.unlink(path)
    finally:
        os.close(fd)


def _held(rec, now, alive, table, taken, decided_at, lead=None):
    """Does this claim still hold? (held, the record to keep in its place), or
    None when that cannot be told on `table` (taken at `taken`; None: no
    table) - it may be older than the copy of the app it would have to show.

    A sighting: against a decision made before its scan ended. Claimed and
    not yet sent: while its launcher lives, for the usual time. Launched: for
    the usual time - until seen running - and against any decision made
    before it. Unresolved: never when made before this Mac started (its
    app, and the queue in it, went with that); else while it is being
    sent (its send lock), then _app_holds."""
    since = float(rec.get("since", 0))
    if rec.get("seen") is True:
        return (decided_at is not None and decided_at < float(rec.get("until", since))), rec
    young = _age(rec, now, lead) < LAUNCH_CLAIM_SECONDS
    if rec.get("launched") is True:
        return young or (decided_at is not None and decided_at < since), rec
    if rec.get("unresolved") is not True:
        return alive(rec.get("pid")) and young, rec
    if rec.get("boot") and _boot_id() and rec["boot"] != _boot_id():
        return False, rec
    if _sending(rec):
        return True, rec
    return _app_holds(rec, alive, table, taken)


def _app_holds(rec, alive, table, taken):
    """An unresolved launch no longer being sent: its event may still be
    queued in the app it went to, so the claim holds while THAT app runs - by
    its own entry in the table (our uid, the app's executable), not a process
    that reused its pid. app_pid None is what every launch records before
    _sent names the app's copies (and what stays if it could not): any copy
    of it of ours holds it, and it is bound to the list of its copies of ours
    a table taken after the claim shows - one or more, as with two the one
    the event went to is not known: it holds while any of them runs, and
    restarting them all clears it. (A bare pid is read too: records written
    before lists; and a record from before apps names iTerm2 by iterm_pid.)
    An app this ccwho does not know (a newer ccwho's) holds. A ps that could
    not be read is "could not tell", and holds; binding, and "gone", happen
    only on a table taken after the claim's since - which is after its send
    was over (_sent, _dated). (Owner, 2026-09-29: a fork is worse than a
    block you can clear by restarting the app - no timing rule releases it.)"""
    app = engine.terms.app_of({"terminal": rec.get("app") or "iterm2"})
    if app is None:
        return True, rec
    held = rec.get("app_pid") if "app_pid" in rec else rec.get("iterm_pid")
    pids = None if held is None else ([held] if type(held) is int else held)
    if pids is not None and not any(alive(p) for p in pids):
        return False, rec
    if table is None:
        return None
    if not engine.terms.parse_procs(table):
        return True, rec
    # a table taken after the claim was written: only such a one can bind it
    # or call its app gone - an older one may predate that copy. (Not after
    # now: _tables' time never is; a (table, taken) given on the wall clock
    # alone - tests' - dated ahead is not trusted.)
    fresh = taken is not None and float(rec.get("since", 0)) < taken <= _now()
    if pids is None:
        found = app.pids(table)
        if found:
            bound = {k: v for k, v in rec.items() if k != "iterm_pid"}
            return True, (dict(bound, app=app.key, app_pid=found) if fresh else rec)
    elif set(pids) & set(app.pids(table)):
        return True, rec
    return (False, rec) if fresh else None

def _take(session_id, pid, now, alive, table, taken, decided_at, decided_mono=None, lead=None,
          taken_mono=None):
    """claim_launch's judgement, under the lock: True taken, False held, or
    the claim's since on the monotonic clock (a float) when it needs a
    process table taken after that - handed out of the section, on no
    reading of the wall clock (_tables). Only a missing file (FileNotFoundError) or a record no ccwho wrote
    (ValueError) is no claim: a file there that cannot be read holds, and so
    does an error while judging one - the guard fails closed (the list
    reloads the engine, never this file). A decision older than
    SIGHTING_SECONDS is refused - judged here, by the clock after any wait
    for the lock, by the monotonic clock (decided_mono); a decision given on
    the wall clock alone is also refused when more than CLOCK_SLACK_SECONDS
    later than the clock now - set back since, its order against what was
    written since is unknown. Why it said no is kept for why_held."""
    wall = _now()
    if taken_mono is not None:
        taken = taken_mono + _skew()                  # the table's time, on the clock now
    if decided_mono is not None:
        # its age on the monotonic clock: no wall clock step makes it old
        old = _mono() + (lead or 0.0) - decided_mono > SIGHTING_SECONDS
        decided_at = decided_mono + _skew()           # the scan's start, on the clock now
    else:
        old = decided_at is not None and not (max(now, wall) - SIGHTING_SECONDS <= decided_at
                                              <= wall + CLOCK_SLACK_SECONDS)
    if old:
        _refusals()[session_id] = ("old list", 0)
        return False
    try:
        rec = _dated(session_id, _read_claim(session_id))
    except (FileNotFoundError, ValueError):
        rec = None                             # no claim, or one no ccwho wrote
    except OSError:
        _refusals()[session_id] = ("unreadable", 0)
        return False                           # there, and cannot be read: it holds
    try:
        verdict = (False, None) if rec is None else _held(rec, now, alive, table, taken, decided_at, lead)
    except Exception:
        verdict = (True, rec)
    if verdict is None:
        return float(rec["since"]) - _skew()    # on the monotonic clock
    held, keep = verdict
    if held:
        if keep is not rec:
            _write_claim(session_id, keep)
        try:
            _refusals()[session_id] = _reason(rec, now, decided_at, lead)
        except Exception:
            _refusals()[session_id] = ("starting", 0)
        return False
    token = uuid.uuid4().hex
    claim = {"pid": pid, "owner": token, "since": now, "sessionId": session_id}
    if lead is None:                    # now: read here, with its clocks
        at, stamp = _clock_now()
        claim.update(since=at, clock=stamp)
    if _write_claim(session_id, claim):
        _unrecorded().pop(session_id, None)
        if pid == os.getpid():
            _tokens()[session_id] = token
        return True
    _tokens().pop(session_id, None)
    # not written (a full disk): launch will say so. What no longer
    # holds for anyone goes; a sighting or a launch still refuses decisions
    # older than it, and stays
    _unrecorded()[session_id] = None
    if rec is None or not (rec.get("seen") is True or rec.get("launched") is True):
        with contextlib.suppress(OSError):
            os.remove(_claim_path(session_id))
    return True


def _tables():
    """One process table for a batch of claims, taken when first needed:
    get(after) -> (table, when it was taken on the wall clock now, the same on
    the monotonic clock). One not taken after `after` - a claim's since, on
    the monotonic clock (_take) - is taken again, if one can be (`after` is
    not ahead of now): a claim is never judged on a table older than it
    (_app_holds). Both are compared on the monotonic clock: no wall clock
    step between the judgement and its table moves either."""
    cached = []

    def get(after=None):
        # a claim dated ahead of now can have no table after it yet: none taken for it
        if not cached or (after is not None and cached[0][1] <= after <= _mono()):
            mono = _mono()
            cached[:] = [(engine.terms.app_snapshot(), mono)]
        table, mono = cached[0]
        return table, mono + _skew(), mono
    return get


def claim_launch(session_id, pid=None, now=None, alive=_pid_alive, decided_at=None, refresh=None,
                 decided_mono=None):
    """Claim the right to start THIS session, across processes. True unless
    another claim holds it.

    resolve_open() reads the world and then the caller launches. Another ccwho -
    a second click, a `restore --open` in another window - can read the same world
    in between and launch the same session, which is the fork the whole guard
    exists to prevent. A new session also takes a moment to appear in
    `claude agents --json`, so the window is real even for one hurried human.
    `decided_at` is when the caller's own scan started (scan()), and
    `decided_mono` the same on the monotonic clock (_mono) - which orders it
    against what was written since whatever the wall clock did: a sighting
    since then refuses it, and so does a scan older than SIGHTING_SECONDS.

    A file per session under $HOME, read, judged and replaced under one lock,
    no daemon. A claim that no longer holds (_held) or that no ccwho wrote is
    taken over - a crashed launcher must not lock a session out forever.
    A process table is taken when the judgement needs one, never under the
    lock - by `refresh(after)` (_tables), which a batch shares: a new one only
    for a claim newer than the table it has. True also when the lock cannot
    be had at all:
    launch then cannot record the launch, and does not send it.
    """
    lead = None if now is None else now - time.time()  # a test's now; None: the clocks now
    now = time.time() if now is None else now
    pid = os.getpid() if pid is None else pid
    _refusals().pop(session_id, None)
    refresh = refresh or _tables()
    table = taken = taken_mono = None
    for _ in range(2):
        try:
            with _claims_locked():
                got = _take(session_id, pid, now, alive, table, taken, decided_at, decided_mono, lead,
                            taken_mono)
        except OSError as ex:
            _unrecorded()[session_id] = _said(ex)   # launch will say so, and why
            _tokens().pop(session_id, None)     # and this call owns no claim
            return True
        if type(got) is bool:
            return got
        got = refresh(got)
        table, taken = got[0], got[1]
        # _tables' (table, taken, monotonic time), put on the clock under the
        # lock; a (table, taken) - tests' - is taken on the wall clock as it is
        taken_mono = got[2] if len(got) > 2 else None
    # its table could not tell either: it holds - an unresolved launch, the
    # only record a table is needed for
    _refusals()[session_id] = ("unresolved", 0)
    return False


def resume_problem(entry):
    """Why `claude --resume` would fail for this saved session, or "".

    Asked by everything that launches one - `open` and `restore --open` - right
    before it does. A saved cwd in a temp dir is gone after the next cleanup, and
    a headless worker leaves no transcript: both opened a window onto an error.
    """
    return engine.entry_problem(entry, os.path.isdir, _saved_finder(entry))


def _saved_finder(entry):
    """Where a saved session's transcript is looked for: its own config dir
    and the known roots - for `open`, `restore --open` and `--check` alike."""
    return engine.manifest_transcript_finder({"sessions": [entry]})


OLD_LIST = "the session list it read is too old to act on (the Mac slept?) - run it again"


def _why_text(reason, session_id, left):
    """Why a launch of a session was held, in words (why_held's reasons) -
    the same for open and restore. The app named is the one its claim says it
    went to."""
    app = _claim_app(session_id)
    return {
        "old list": OLD_LIST,
        "newer": "it was launched or seen running after the list was read - run it again",
        "unreadable": (f"its claim file cannot be read: {_claim_path(session_id)}."
                       " Remove it if no ccwho is launching it"),
        "unresolved": f"an earlier launch did not finish inside {app.label}; {may_still_run(app)}",
        "sending": ("an earlier launch is still being sent - its ccwho is gone, its osascript"
                    f" runs on; {may_still_run(app)}"),
        "cut off": f"an earlier launch was {cut_off(app)}; try again in {left} s",
    }.get(reason, "it is already starting in another window")


def _claim_app(session_id):
    """The app a claim says its launch went to: iTerm2 for a record from
    before apps, or one that cannot be read."""
    try:
        key = _read_claim(session_id).get("app") or "iterm2"
    except (OSError, ValueError):
        key = "iterm2"
    return engine.terms.app_of({"terminal": key}) or engine.terms.ITERM2


def known_apps(installed=None):
    """sessionId -> the app the newest saved record of it that names one says
    it was in (_record_app): every manifest read once, whatever the number of
    sessions asked about. `installed`: a caller's _installed_once."""
    d, out, installed = restore_dir(), {}, installed or _installed_once()
    for n in reversed(manifest_names()):
        try:
            with open(os.path.join(d, n)) as fh:
                man = json.load(fh)
        except (OSError, ValueError, RecursionError):
            continue
        for e_ in engine.saved_entries(man):
            sid = e_.get("sessionId")
            if isinstance(sid, str) and sid not in out:
                app = _record_app(e_, installed)
                if app is not None:
                    out[sid] = app
    return out


def _record_key(record):
    """The key of the app a saved record names, or "". A record from before
    apps has no "terminal": its pane id says iTerm2; one that says "" was in
    no app."""
    key = record["terminal"] if "terminal" in record else ("iterm2" if record.get("pane") else "")
    return key if isinstance(key, str) else ""


def _record_app(record, installed=None):
    """The app a saved record names (_record_key), unless it is gone from this
    Mac, or None. An app removed since names nothing - a window there would
    fail every time. One Spotlight could not find out about (installed: None)
    still does: the record says it was there. (terms.default_app, choosing
    for nothing that names an app, takes None the other way: Terminal.app,
    which always is.) `installed` is a caller's _installed_once, for many
    records."""
    key = _record_key(record)
    app = engine.terms.app_of({"terminal": key}) if key else None
    return app if app is not None and (installed or _installed_once())(app) is not False else None


def _installed_once():
    """App.present, asked once an app (Spotlight may be asked): for a batch
    of records."""
    seen = {}

    def installed(app):
        if app.key not in seen:
            seen[app.key] = app.present()
        return seen[app.key]
    return installed


def window_app(session_id):
    """The terminal app a new window for this session opens in (D6): the one
    the newest saved record that names one says (known_apps); else where you
    are (terms.default_app). A session that has a tab is jumped to, never
    given a new window - so the app a new window opens in is never a running
    row's."""
    installed = _installed_once()
    app = known_apps(installed).get(session_id) if session_id else None
    return app or engine.terms.default_app(os.environ, installed=installed, by_tool=True)


def saved_index():
    """The session index as last saved: what the list's search found a session
    in. Not brought up to date: that walks every transcript - ~11 s cold, and
    never done on a root whose volume hangs - and the reopen held `o`'s lock
    while it walked. (The reopen's own scan still reads the transcripts of the
    sessions that run; the walk was the long part, not the only read.)"""
    return index.load(index_path())


def indexed_entry(session_id):
    """A session the session index knows, as a save records one: its folder, and
    its config dir when that is not ~/.claude - `claude --resume` finds a session
    only in the config dir it runs with. None when the index does not know it."""
    e_ = saved_index().get(session_id) if session_id else None
    if not isinstance(e_, dict):
        return None
    # the transcript is <config dir>/projects/<folder>/<id>.jsonl
    root = os.path.dirname(os.path.dirname(os.path.dirname(str(e_.get("path") or ""))))
    conf = "" if not root or root == os.path.expanduser("~/.claude") else root
    return {"sessionId": session_id, "cwd": e_.get("cwd", ""),
            "project": e_.get("project", ""), "configDir": conf}


# A terminal's name - s032, ttys032, /dev/ttys032 - names a running session:
# an ended one has no terminal, and words of one that hold it are no match.
# macOS names them ttys000 and up (kern.tty.ptmx_max is 511): an s and three
# digits. a123 is a short id, v2 and h264 are words.
_TTY_WORD = re.compile(r"(?:/dev/)?(?:tty)?s[0-9]{3}\Z", re.I)
# One token of hex (a digit in it): a short id, an id's start - or a pid.
_ID_WORD = re.compile(r"[0-9a-f-]*[0-9][0-9a-f-]*\Z", re.I)
# One token of hex letters (bdfe): a short id, or a word.
_HEX_WORD = re.compile(r"[a-f-]+\Z", re.I)
# One token of hex at all: shorter than a short id as ccwho prints it (four),
# it is a word - 42, e2e, add - and an id is no match for it.
_HEX_TOKEN = re.compile(r"[0-9a-f-]+\Z", re.I)
SHORT_ID = 4


def _named_by_words(row, me, query):
    """Is this row one that words may name? Not the caller's own (engine.
    agent_id): Claude Code titles a session from its conversation, so an agent
    sent to find a session works in one titled with the words it was given.
    By its id, its tty or its pid it is still what the caller named."""
    if not me or me not in engine.answers_for(row):
        return True
    q = query.lower()
    return bool(engine.match_terminal([row], query)) or any(
        str(s).lower().startswith(q) for s in engine.answers_for(row) if s)


def _named_word_by_word(rows, query):
    """The running rows whose shown names - title, name, tab name, project -
    hold every word of `query`, each anywhere (match_rows takes it as one
    phrase)."""
    words = query.lower().split()

    def names(r):
        return " ".join(str(r.get(k) or "") for k in ("title", "name", "tab_title", "project")).lower()
    return [r for r in rows if words and all(w in names(r) for w in words)]


def _text_of(e_):
    """What a found session says of itself, its id aside, in lowercase."""
    return " ".join(str(e_.get(k) or "") for k in
                    ("title", "topic", "project", "name", "recap")).lower()


def _not_from_an_id_s_middle(query, found):
    """The sessions the search found, less those it found only in the middle of
    an id: a word of hex letters (bdfe) is a short id there - its start - or a
    word of the title."""
    q = query.lower()

    def kept(e_):
        sid = str(e_.get("sessionId") or "").lower()
        return sid.startswith(q) or q not in sid or q in _text_of(e_)
    return [e_ for e_ in found if kept(e_)]

CODEX_UNREAD = "the Codex threads that run now could not be read"
OPEN_USAGE = ("usage: ccwho open <session>   its id, a short id, its name, its tty, its pid,"
              " or words of its title")


def open_session(argv, from_index=False, live_only=False):
    """Get me to this session: focus its window if it is up, give a background
    one a window, reopen it if it ended.

    <session> is any name a session answers to (engine.match_rows): its id, a
    short id, its name, its tty, its pid, words of its title. The running
    sessions first, by what the list shows of them; words that match none of
    them are looked for as `ccwho ls` finds them - the ended sessions, and a
    running one found only by what was said in it. Several matches open
    nothing: they are named, exit 2. `live_only` (a ccwho://jump link, which names a tty or a
    pid): a running session - no search, no reopen.

    The verb is decided HERE, against the world at click time, not baked into the
    link when the list was printed. After a reboot every link in a restore list
    resolves to "reopen"; ten minutes later the same link focuses the window it
    just made.

    It reopens what a save holds. `from_index` (the command line, and the
    list's Enter on an ended session, reopen_ended) also reopens what only the
    session index knows - not a ccwho:// link, which any app can send.
    """
    query = " ".join(a for a in argv if not a.startswith("-")).strip()
    if not query:
        print("ccwho open: give it a session: its id, name, tty, pid or words of its title",
              file=sys.stderr)
        print(OPEN_USAGE, file=sys.stderr)
        return 2
    status = {}
    rows, fleet = scan(cache={}, status=status, samples=0)
    source_ok = status.get("source_ok", False)
    row = None
    me = engine.agent_id(os.environ)         # an agent's own session, or None
    if engine._LINK_SESSION_ID.match(query):
        sid = query.lower()                 # running, parked, saved, or indexed
        seen = [r for r in rows + engine.codex_rows(fleet)
                if r.get("sessionId") == sid or sid in (r.get("parked") or [])]
        if seen:
            # seen running: decided from its own row, as a short id is
            row, rows, source_ok = seen[0], seen[:1], True
    else:
        terminal = live_only or _TTY_WORD.match(query)
        # a terminal's name is matched as one: its tty or its pid, not a title
        named = [r for r in rows if _named_by_words(r, me, query)]
        # one of a session's own names is that session (D12), the caller's too
        one, rc = (None, None) if terminal else _named_one("open", query, rows)
        if rc:
            return rc
        hits = engine.match_terminal(rows, query) if terminal else [one] if one else (
            engine.match_rows(named, query) or _named_word_by_word(named, query))
        id_word = not terminal and len(query) >= SHORT_ID and _ID_WORD.match(query)
        if not hits and not terminal:
            live, ended = matches(query, rows)
            # a running session the search found by what was said in it - its
            # recap, your prompts - was not named by what the list shows: it is
            # a candidate as an ended one is, and never the caller's own (its
            # prompt holds the very words it asked for)
            live = [r for r in live if not (me and me in engine.answers_for(r))]
            # nor in the ended: a scan that missed it calls it ended
            ended = [e_ for e_ in ended if not (me and e_.get("sessionId") == me)]
            if id_word:
                # an id is matched by its start (match_rows: like a git short
                # sha) - four hex from its middle, or a pid, is no short id
                live, ended = [], [e_ for e_ in ended if
                                   str(e_.get("sessionId") or "").lower().startswith(query.lower())]
            elif _HEX_TOKEN.match(query) and len(query) < SHORT_ID:
                # too short for a short id: a word of what it says of itself
                live = [e_ for e_ in live if query.lower() in _text_of(e_)]
                ended = [e_ for e_ in ended if query.lower() in _text_of(e_)]
            elif _HEX_WORD.match(query):
                live = _not_from_an_id_s_middle(query, live)
                ended = _not_from_an_id_s_middle(query, ended)
            hits = list(live) + list(ended)
        if not hits:
            read = ("a terminal" if terminal else "the start of an id" if id_word else "")
            hint = (f" - read as {read}; `ccwho ls {query}` searches every word"
                    if read and not live_only else "")
            print(f"ccwho open: no {'running ' if terminal else ''}session matches {query!r}{hint}",
                  file=sys.stderr)
            return 1
        if len(hits) > 1:
            print(f"ccwho open: {query!r} matches {len(hits)} sessions - be more specific:",
                  file=sys.stderr)
            for line in engine.pick_lines(hits[:10]):          # ten, as `ccwho ls` shows
                print(f"  {line}", file=sys.stderr)
            if len(hits) > 10:
                print(f"  ... and {len(hits) - 10} more - more words narrow it", file=sys.stderr)
            _name_one_by_id("open", hits[0], rows)
            return 2
        sid = hits[0].get("sessionId", "")
        if any(hits[0] is r for r in rows):
            # seen running: what to do with it is decided from its own row
            row, rows, source_ok = hits[0], [hits[0]], True
    entries = known_entries()
    if from_index and not any(e_.get("sessionId") == sid for e_ in entries):
        entries += [e_ for e_ in (indexed_entry(sid),) if e_]
    if codex_unread(fleet) and any(engine.is_codex(e_) and e_.get("sessionId") == sid for e_ in entries):
        print(f"ccwho open: not reopening {sid} - {CODEX_UNREAD}", file=sys.stderr)
        return 4                            # could not tell
    action, value = engine.resolve_open(sid, rows, entries, source_ok=source_ok)
    if action == "jump":
        # the row it was seen in - a parked terminal's, for a job it parked
        row = row or next(r for r in rows if r.get("sessionId") == sid
                          or sid in (r.get("parked") or []))
        return _focus(row)
    if action == "attach":
        # Running, with no window: give it one. `claude attach` opens a session
        # that is already running; reopening it would fork the conversation.
        # In the app it was last seen in, else where you are (D6)
        app = window_app(sid)
        _LOCAL.send_began = True                # a window may still open (_interruptible)
        trouble = engine.terms.open_window(app, value, ACTION_DEADLINE)
        if trouble:
            print(f"ccwho open: {trouble}", file=sys.stderr)
            return 1
        print(f"attached {sid} in a new window")
        return 0
    if action == "program":
        print(f"ccwho open: {value}", file=sys.stderr)
        return 1
    if action == "unknown":
        print(f"ccwho open: {value} - not reopening anything.", file=sys.stderr)
        print("  Check that `claude` is on PATH and `claude agents --json` answers.",
              file=sys.stderr)
        return 4                            # could not tell
    if action == "resume" and me and sid == me:
        # the caller runs this very command: a resume would fork it
        print(f"ccwho open: not reopening {sid} - it is the session this runs in",
              file=sys.stderr)
        return 1
    if action == "held":
        entry = next((e_ for e_ in entries if e_.get("sessionId") == sid), {})
        print(f"ccwho open: not reopening {sid} - {resume_problem(entry) or value}", file=sys.stderr)
        return 1
    if action == "resume":
        entry = next((e_ for e_ in entries if e_.get("sessionId") == sid), {})
        why = resume_problem(entry)
        if why:
            print(f"ccwho open: not reopening {sid} - {why}", file=sys.stderr)
            return 1
        app = window_app(sid)                    # the app it was saved in, else where you are
        why = engine.terms.resuming(app, status.get("seen_at"))
        if why:
            print(f"ccwho open: not reopening {sid} - {why}", file=sys.stderr)
            return 1
        if not claim_launch(sid, decided_at=status.get("seen_at"), decided_mono=status.get("seen_mono")):
            reason, left = why_held(sid)
            print(f"ccwho open: not launching {sid} - {_why_text(reason, sid, left)}.", file=sys.stderr)
            return 1
        if app.by_tool:
            opened, wrong = launch_in_tabs(app, [(sid, value)], ACTION_DEADLINE)
            why = "; and ".join(wrong)
        else:
            opened, why = launch(app, app.run_script(value), ACTION_DEADLINE, [sid])
        if not opened:
            print(f"ccwho open: {why}", file=sys.stderr)
            return 1
        print("reopened %s" % sid)
        return 0
    found = next((e_ for e_ in entries if e_.get("sessionId") == sid), None) if from_index else None
    if found:
        # the index knows it, and no resume line builds from what it knows
        why = resume_problem(found) or "no resume line can be built"
        print(f"ccwho open: not reopening {sid} - {why}", file=sys.stderr)
        return 1
    print("ccwho open: %s is neither running nor in any saved manifest" % (sid or "?")
          + (", and its transcript is gone" if from_index else ""), file=sys.stderr)
    return 1


def url(argv):
    """Dispatch a ccwho:// URL. The registered handler forwards them all here, so
    it never needs updating for a new verb - and nothing it does not recognise
    reaches a verb at all."""
    verb, target = engine.parse_ccwho_url(argv[0] if argv else "")
    if verb == "open":
        return open_session([target])
    if verb == "jump":
        return open_session([target], live_only=True)
    print("ccwho url: " + ("not a ccwho:// link I understand" if argv
                           else "give it one ccwho:// link"), file=sys.stderr)
    print(COMMAND_TAKES["url"][3], file=sys.stderr)
    return 2


PS_FLAGS = ("--port", "--helpers", "--json", "--full")
PS_USAGE = "usage: ccwho ps [--port N] [--helpers] [--json] [--full]"


def ps(argv):
    """Every process an agent started: its session, its ports, its command.

    The plain view of what the list shows - for a terminal, a script, or an
    agent told to clean up after itself (--json). Helpers (MCP servers and the
    like) only with --helpers; `--port N` answers "who holds :N".
    """
    bad = [a for a in argv if a.startswith("-") and a not in PS_FLAGS
           and not a.startswith("--port=")]
    if bad:
        print(f"ccwho ps: unknown option(s): {' '.join(bad)}", file=sys.stderr)
        print(PS_USAGE, file=sys.stderr)
        return 2
    port = None
    given = [a for a in argv if a.startswith("--port=")]
    if "--port" in argv or given:
        # `--port N` and `--port=N` ask the same question
        raw = (given[0].split("=", 1)[1] if given else _arg(argv, "--port", "")).lstrip(":")
        if not (raw.isascii() and raw.isdigit() and 0 < int(raw) <= 65535):
            print("ccwho ps: --port needs a port number, e.g. --port 3000",
                  file=sys.stderr)
            return 2
        port = int(raw)
    # --full: the whole command line, redacted - best effort, so never the default
    full = "--full" in argv
    rows, fleet = scan(cache={}, samples=0)      # its lines show no stuck work
    fleet = fleet if isinstance(fleet, dict) else {}
    if not fleet.get("procs_ok", True):
        # 4, could not tell: 1 is "no agent holds it", and a script acts on 1
        print("ccwho ps: processes unknown - ps or the environment read failed",
              file=sys.stderr)
        return 4
    # a port question asks about every holder, helpers included
    listed = engine.ps_listing(rows, fleet, show_all="--helpers" in argv or port is not None)
    known = fleet.get("ports_ok", True)
    if port is not None:
        if not known:
            # not 1: "nobody holds it" is an answer, and this is not one
            print(f"ccwho ps: ports unknown - lsof could not be asked, so who holds"
                  f" :{port} is not known", file=sys.stderr)
            return 4
        listed = [p for p in listed if port in p.get("ports", [])]
        if not listed and port in (fleet.get("unknown_ports") or []):
            held = ", ".join(f"{engine.procs.printable(str(h.get('name')))} (pid {h.get('pid')})"
                             for h in (fleet.get("unknown_holders") or {}).get(port) or [])
            print(f"ccwho ps: :{port} is held by {held or 'a process'}, whose environment"
                  f" could not be read - who started it is not known", file=sys.stderr)
            return 4
        if not listed:
            print(f"ccwho ps: nothing an agent started holds :{port}", file=sys.stderr)
            return 1
    if "--json" in argv:
        keep = ("pid", "ports", "command", "group", "who", "harness",
                "orphan", "helper", "why") + (("command_full",) if full else ())
        # ports unknown is null, not [] - a script must not read "holds nothing";
        # its session is a reference, {sessionId, name}: the process's own keys
        # stay its own (its pid is not the session's), null for no session
        names = {sid: r.get("name") or "" for r in rows for sid in engine.answers_for(r)}
        ref = (lambda sid: {"sessionId": sid, "name": names.get(sid, "")}
               if isinstance(sid, str) and sid else None)
        print(json.dumps([dict({k: p.get(k) for k in keep}, session=ref(p.get("session")),
                               ports=p.get("ports") if known else None)
                          for p in listed], indent=2))
        return 0
    if not listed:
        print("no processes started by agents")
        return 0
    for p in listed:
        ports = (" ".join(f":{n}" for n in p.get("ports", [])) or "-") if known else "?"
        print(f"{p['pid']:<7} {ports:<14} {engine.ps_who(p, 40):<40} "
              + (p.get("command_full", "") if full
                 else engine.truncate(p.get("command", ""), 60)))
    return 0


KILL_USAGE = "usage: ccwho kill <pid>|:<port>|<session> [--pid] [--dry-run] [--yes] [--force]"
KILL_FLAGS = ("--dry-run", "--yes", "--force")


def _kill_target(argv, clean):
    """(mode, target) from the arguments, or None: a usage error."""
    flags = [a for a in argv if a.startswith("-")]
    words = [a for a in argv if not a.startswith("-")]
    if any(f not in KILL_FLAGS + (("--mine",) if clean else ("--pid",)) for f in flags):
        return None
    if clean:
        return None if words else (("mine", None) if "--mine" in flags else ("clean", None))
    if len(words) != 1:
        return None
    w = words[0]
    # a session, as `ccwho open` names it: a short id or a name - a letter in
    # it, so a pid is never read as one - or its full id, or a short id led by
    # a zero (a pid has none)
    if ((re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", w) and re.search(r"[A-Za-z]", w))
            or engine.procs._UUID.fullmatch(w) or re.fullmatch(r"0[0-9]{3,7}", w)):
        return None if "--pid" in flags else ("query", w)
    digits = w[1:] if w.startswith(":") else w
    if not (digits.isascii() and digits.isdigit() and len(digits) < 8 and digits[0] != "0"):
        return None                         # no sign, no leading zero: one spelling each
    if w.startswith(":"):
        return None if int(digits) > 65535 or "--pid" in flags else ("port", digits)
    return ("pid", int(digits)) if "--pid" in flags else ("digits", int(digits))


def _can_ask(stdin, stdout):
    """A person can answer only what they see: the list and the question go to
    stdout, the answer comes from stdin - both must be the terminal."""
    try:
        return bool(stdin.isatty() and stdout.isatty())
    except (AttributeError, ValueError, OSError):   # none, or closed
        return False


def _ask(prompt):
    """The question on stdout, where the list is (input() writes it to stderr);
    one line of stdin as the answer. The end of input raises EOFError: no.
    What was typed before the question is thrown away: reading the machine
    takes a second, and a "y" typed in it would confirm a list nobody saw."""
    try:
        fd = sys.stdin.fileno()
    except (AttributeError, ValueError, OSError):
        fd = None                           # no file behind it: nothing typed ahead
    if fd is not None and os.isatty(fd):
        import termios
        try:
            termios.tcflush(fd, termios.TCIFLUSH)
        except (termios.error, OSError):
            raise EOFError from None        # typed-ahead text may still be there: no
    sys.stdout.write(prompt)
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    return line


def _names_exactly(row, word):
    """`word` is one of the row's own names - an id prefix, its name, its tty -
    not a piece of its title."""
    w = word.strip().lower()
    tty = row.get("tty") or ""
    return bool(w) and ((row.get("sessionId") or "").lower().startswith(w)
                        or w == (row.get("name") or "").lower()
                        or w in (tty.lower(), engine.short_tty(tty).lower()))


def _named_one(cmd, word, rows):
    """The one session `word` names by one of its own names (engine.named_by):
    (row, None). (None, None): none - the command may search. (None, 2): it
    names several, by one rule or by two (a name and another's id start) -
    each listed with how the word names it, and the id to type."""
    named = engine.named_by(rows, word)
    if len(named) == 1:
        return named[0][0], None
    if not named:
        return None, None
    print(f"ccwho {cmd}: {word!r} names {len(named)} sessions:", file=sys.stderr)
    lines = engine.pick_lines([r for r, _ in named])
    w = max(len(line) for line in lines)
    for line, (_r, rule) in zip(lines, named):
        print(f"  {line:<{w}}   ({engine.NAME_RULES[rule]})", file=sys.stderr)
    _name_one_by_id(cmd, named[0][0], rows)
    return None, 2


def _name_one_by_id(cmd, row, rows):
    """The fix line of a refusal that found several: the id that names one. A
    running one by the start of its id; an ended one, which no start names
    among the running `rows`, by the whole of it - a short one is a word the
    search finds again, in another id's middle."""
    print(f"name one by its id: ccwho {cmd} {engine.unique_id(row, rows)}", file=sys.stderr)


def _one_session(cmd, word, rows, exact, nothing):
    """(the one live session `word` names, None), or (None, exit code) after
    saying why: none (1), several (2), a loose word when `exact` - nobody
    reads the list, so a word found in a title is no one's choice (2) - or the
    sessions not read (4, could not tell; interrupted 130). `nothing` ends each
    refusal; each line names `cmd`, the command that asked."""
    try:
        live = rows()
    except KeyboardInterrupt:
        print(f"ccwho {cmd}: interrupted - {nothing}", file=sys.stderr)
        return None, 130
    except Exception as err:
        print(f"ccwho {cmd}: the sessions could not be read ({type(err).__name__})"
              f" - {nothing}", file=sys.stderr)
        return None, 4
    row, rc = _named_one(cmd, word, live)
    if rc:
        return None, rc
    hits = [row] if row else engine.match_rows(live, word)
    if not hits:
        print(f"ccwho {cmd}: no live session matches {word!r} - what an ended session"
              f" left: ccwho clean", file=sys.stderr)
        return None, 1
    if len(hits) > 1:
        print(f"ccwho {cmd}: {word!r} matches {len(hits)} sessions - be more specific:",
              file=sys.stderr)
        for line in engine.pick_lines(hits):
            print(f"  {line}", file=sys.stderr)
        _name_one_by_id(cmd, hits[0], live)
        return None, 2
    if exact and not row and not _names_exactly(hits[0], word):
        print(f"ccwho {cmd}: {word!r} found {engine.pick_line(hits[0])} - with no one to"
              f" confirm, name it exactly: its id, name or tty", file=sys.stderr)
        return None, 2
    print(f"session {engine.pick_line(hits[0])}")
    return hits[0], None


def _live_rows():
    """The live sessions, or an error: an unread feed is no "no match"."""
    status = {}
    rows, _ = scan(cache={}, status=status, samples=0)
    if not status.get("source_ok", True):
        raise LookupError("claude agents could not be read")
    return rows


def kill_cli(argv, clean=False, seams=None):
    """`ccwho kill <pid>|:<port>|<session>` and `ccwho clean [--mine]`.

    A person sees every process the kill takes, each with what ccwho doubts
    about it, and answers on a terminal; --yes skips the question; with no
    terminal and no --yes the list is printed and the exit is 3. An agent - a
    session id in ccwho's own environment - is never asked, and kill_plan takes
    only its own session's work. Right before each signal the signaller checks
    again (engine.carry_out). Exit 0 all killed, 1 not all (or nothing), 2
    usage or several matches, 3 needs --yes, 4 could not tell (nothing killed),
    130 interrupted before any signal. `seams` replaces the machine (tests)."""
    cmd = "clean" if clean else "kill"
    s = {"build": lambda mine=None, status=None: engine.build_world(mine, status=status),
         "ask": lambda prompt: _ask(prompt), "tty": lambda: _can_ask(sys.stdin, sys.stdout),
         "env": os.environ,
         "carry": engine.carry_out, "rows": _live_rows}
    s.update(seams or {})
    parsed = _kill_target(argv, clean)
    if parsed is None:
        words = [a for a in argv if not a.startswith("-")]
        w = words[0] if words else ""
        why = ("give it one pid" if not w and "--pid" in argv
               else "give it one pid, :port or session" if not w
               else f"{w!r} is no pid" if "--pid" in argv
               else f"{w!r} is no port (1-65535, no leading zero)"
               if w.startswith(":") and w[1:].isdigit()
               else f"{w!r} is no pid, :port or session")
        print(f"ccwho {cmd}: {why}", file=sys.stderr)
        print(COMMAND_TAKES[cmd][3], file=sys.stderr)     # its own usage
        return 2
    mode, target = parsed
    asked_digits = mode == "digits"          # a pid, unless it starts a session id
    mode = "pid" if asked_digits else mode
    env = s["env"]
    mine = engine.agent_id(env)             # an agent: its own session's work only
    if mode == "query":
        # a live session: what it started (the owner's D12)
        row, rc = _one_session(cmd, target, s["rows"], "--yes" in argv or mine is not None,
                               "nothing killed")
        if row is None:
            return rc
        mode, target = "session", row.get("sessionId") or ""
    if mode == "mine":
        target = mine
    status = {}
    try:
        world = s["build"](mine=mine, status=status)
        if status.get("trouble"):
            print(f"ccwho {cmd}: {status['trouble']} - nothing killed", file=sys.stderr)
            return 4                        # could not tell
        starts = [x.get("sessionId") for x in world["sessions"]
                  if asked_digits and (x.get("sessionId") or "").startswith(str(target))]
        if starts:
            # a short id is four hex, often all digits: asked, never guessed
            print(f"ccwho {cmd}: {target} is a pid and the start of a session id - the session:",
                  file=sys.stderr)
            for sid in starts:
                print(f"  ccwho kill {sid}", file=sys.stderr)
            print(f"  the pid: ccwho kill {target} --pid", file=sys.stderr)
            return 2
        if mode == "pid":
            row = world["table"].get(target)
            target = {"pid": target, "start": row[1] if row else ""}
        plan = engine.procs.kill_plan(mode, target, world)
    except KeyboardInterrupt:
        print(f"ccwho {cmd}: interrupted - nothing killed", file=sys.stderr)
        return 130
    except Exception as err:        # its text may hold a command line: the type only
        print(f"ccwho {cmd}: failed ({type(err).__name__}) - nothing killed", file=sys.stderr)
        return 1
    kill, spare = plan["kill"], plan["spare"]
    for line in engine.kill_list_lines(plan, f"ccwho {cmd}"):
        print(line)
    if not kill:
        return 4 if plan.get("unread") else 1      # 4: a source could not be read
    # a tree refused (not clean's "outside" spares): the real run could not take it all
    refused = any(not e.get("outside") for e in spare)
    if "--dry-run" in argv:
        print("dry run - nothing killed")
        return 1 if refused else 0
    if mine is None and "--yes" not in argv:
        if not s["tty"]():
            print(f"would kill {len(kill)} process{'es' if len(kill) != 1 else ''}"
                  f" (listed above) - add --yes to do it")
            return 3
        try:
            answer = s["ask"](f"kill these {len(kill)}? [y/N] ")
        except EOFError:
            answer = ""
        except KeyboardInterrupt:
            print(f"\nccwho {cmd}: interrupted - nothing killed", file=sys.stderr)
            return 130
        if answer.strip().lower() not in ("y", "yes"):
            print("nothing killed")
            return 1
    try:
        r = s["carry"](mode, target, kill, force="--force" in argv, mine=mine)
    except (Exception, KeyboardInterrupt) as err:
        interrupted = isinstance(err, KeyboardInterrupt)
        if getattr(err, "ccwho_nothing_signalled", False):
            what = "interrupted" if interrupted else f"failed ({type(err).__name__})"
            print(f"ccwho {cmd}: {what} - nothing killed", file=sys.stderr)
            return 130 if interrupted else 1
        # the signaller had started: what it signalled is not known here
        print(f"ccwho {cmd}: {'interrupted' if interrupted else f'failed ({type(err).__name__})'}"
              f" - some of these may have been signalled; run ccwho ps", file=sys.stderr)
        return 1
    try:
        lines, rc = engine.kill_report_lines(r, refused, f"ccwho {cmd}")
        for line in lines:
            print(line)
        return rc
    except (Exception, KeyboardInterrupt):
        print(f"\nccwho {cmd}: stopped while reporting - run ccwho ps to see what still runs",
              file=sys.stderr)
        return 1


STOP_USAGE = "usage: ccwho stop <session> [--and-procs] [--dry-run] [--yes]"
STOP_FLAGS = ("--and-procs", "--dry-run", "--yes")


def _claude_stop(sid, config_dir=None):
    """`claude stop <job>`: (exit code, its text). The job is the session id's
    first eight (the full id is "No job matching"), in the session's own config
    dir, as `claude attach` needs it (engine.attach_command)."""
    # a default-dir session has none - whatever dir ccwho's own shell names
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"}
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    done = subprocess.run(["claude", "stop", engine.daemon_short(sid)], capture_output=True,
                          text=True, timeout=30, env=env)
    return done.returncode, (done.stderr or done.stdout or "")


def _not_known(plan):
    """kill_plan took nothing and cannot say what runs: a "why" (it comes only
    with an empty plan) that is not "nothing left"."""
    return bool(plan.get("why")) and plan["why"] != engine.procs.SESSION_LEFT_NOTHING


STOP_WAIT = 10         # seconds for a stopped session to leave the list and the table


def _session_gone(row):
    """True: the session is no longer listed and its claude process has ended
    (ps: no signal). False: it still runs. None: not known (the feed or ps
    could not be read)."""
    try:
        if any(r.get("sessionId") == row.get("sessionId") for r in _live_rows()):
            return False
        pid = row.get("pid")
        if isinstance(pid, int) and pid > 1:
            done = subprocess.run(["ps", "-p", str(pid), "-o", "pid="], capture_output=True,
                                  text=True, timeout=5)
            if done.returncode == 0 or done.stdout.strip():
                return False                # its claude runs
            # ps says nothing, and no error: the pid is gone. An error: not known
            return None if done.stderr.strip() else True
        return True
    except Exception:
        return None


def stop_cli(argv, seams=None):
    """`ccwho stop <session> [--and-procs]` (the owner's D11, 2026-09-27).

    A background session is stopped with `claude stop <id>`, which keeps its
    conversation (`claude attach` brings it back). An interactive one is never
    signalled: it runs in a window, and that is where to end it. The session is
    named as `ccwho kill` names one. --and-procs also kills what it started
    (kill_plan's "session" list, shown first; one question covers both) -
    after the stop, and only when the stop worked. Without it, what the session
    left running is said. An agent stops no session. Exit 0 done, 1 not (or
    not all), 2 usage, 3 needs --yes, 4 could not tell (the session list, or
    with --and-procs the machine, could not be read), 130 interrupted."""
    s = {"build": lambda mine=None, status=None: engine.build_world(mine, status=status),
         "ask": lambda prompt: _ask(prompt), "tty": lambda: _can_ask(sys.stdin, sys.stdout),
         "env": os.environ, "carry": engine.carry_out, "rows": _live_rows,
         "stop": _claude_stop, "gone": _session_gone, "sleep": time.sleep,
         "clock": time.monotonic}
    s.update(seams or {})
    flags = [a for a in argv if a.startswith("-")]
    words = [a for a in argv if not a.startswith("-")]
    parsed = _kill_target(words, False) if len(words) == 1 else None
    if any(f not in STOP_FLAGS for f in flags) or parsed is None or parsed[0] != "query":
        print("ccwho stop: " + (f"{words[0]!r} is a number - stop takes no pid; give its name"
                                " or tty (`ccwho ls` shows them), or its full id"
                                " (`ccwho ls --json`)"
                                if words and words[0].isdigit() else
                                f"cannot take {words[0]!r} - give its id, name or tty as"
                                " `ccwho ls` shows them"
                                if words else "give it one session: its id, name or tty"),
              file=sys.stderr)
        print(STOP_USAGE, file=sys.stderr)
        return 2
    word = words[0]
    if engine.agent_id(s["env"]) is not None:
        print(f"ccwho stop: an agent does not stop sessions - nothing stopped", file=sys.stderr)
        return 1
    row, rc = _one_session("stop", word, s["rows"], "--yes" in argv, "nothing stopped")
    if row is None:
        return rc
    sid, conf = row.get("sessionId") or "", row.get("configDir") or None
    job = f"claude stop {engine.daemon_short(sid)}"
    # `claude attach` keeps it "background": someone may be using it in a window
    tty = engine.short_tty(row.get("tty") or "")
    seen = f" - it is open in a window ({tty})" if tty and row.get("windowed") else ""
    if row.get("kind") != "background":
        print(f"ccwho stop: it runs in a window{f' ({tty})' if tty else ''} - ccwho does not"
              f" stop it; end it there (/exit). To find it: ccwho open {word}", file=sys.stderr)
        return 1
    procs_ = "--and-procs" in argv
    plan, kill, refused = None, [], False
    if procs_:
        status = {}
        try:
            world = s["build"](mine=None, status=status)
            if status.get("trouble"):
                print(f"ccwho stop: {status['trouble']} - nothing stopped", file=sys.stderr)
                return 4                    # could not tell
            plan = engine.procs.kill_plan("session", sid, world)
        except KeyboardInterrupt:
            print(f"ccwho stop: interrupted - nothing stopped", file=sys.stderr)
            return 130
        except Exception as err:
            print(f"ccwho stop: failed ({type(err).__name__}) - nothing stopped", file=sys.stderr)
            return 1
        for line in engine.kill_list_lines(plan, "ccwho stop"):
            print(line)
        kill = plan["kill"]
        # a tree refused, or what it started not known: not all of it can go
        refused = (any(not e.get("outside") for e in plan["spare"])
                   or _not_known(plan))
    # not all of it can go because the machine could not be read: could not tell
    no = 4 if plan and plan.get("unread") else 1
    print(f"and stop the session: {job} - its conversation is kept{seen}"
          if kill else f"stop the session: {job} - its conversation is kept{seen}")
    if "--dry-run" in argv:
        print("dry run - nothing stopped")
        return no if refused else 0
    if "--yes" not in argv:
        what = (f"stop it and kill these {len(kill)}" if kill else "stop it") + (
            f" - it is open in a window ({tty})" if seen else "")
        if not s["tty"]():
            print(f"would {what} (listed above) - add --yes to do it")
            return 3
        try:
            answer = s["ask"](f"{what}? [y/N] ")
        except EOFError:
            answer = ""
        except KeyboardInterrupt:
            print(f"\nccwho stop: interrupted - nothing stopped", file=sys.stderr)
            return 130
        if answer.strip().lower() not in ("y", "yes"):
            print("nothing stopped")
            return 1
    try:
        code, _text = s["stop"](sid, conf)  # its text may name paths: not shown
    except KeyboardInterrupt:
        print(f"ccwho stop: interrupted - the session may have been stopped; run ccwho ls",
              file=sys.stderr)
        return 130
    except Exception as err:
        print(f"ccwho stop: could not stop it ({type(err).__name__}) - nothing killed",
              file=sys.stderr)
        return 1
    if code:
        print(f"ccwho stop: could not stop it (claude stop exited {code}) - nothing killed",
              file=sys.stderr)
        return 1
    # claude's word is not enough: what it started is killed only once the
    # session is gone - listed no more, its claude ended
    # a deadline by the clock: one read of the feed takes a second or more
    deadline = s["clock"]() + STOP_WAIT
    try:
        while not (gone := s["gone"](row)):
            if s["clock"]() >= deadline:
                what = ("its end could not be confirmed" if gone is None
                        else "the session still runs")
                print(f"ccwho stop: claude stop said done, but {what} - nothing killed;"
                      f" run ccwho ls", file=sys.stderr)
                return 4 if gone is None else 1     # 4: could not tell
            s["sleep"](0.5)
    except KeyboardInterrupt:
        print(f"ccwho stop: interrupted - the session may have been stopped; nothing killed;"
              " run ccwho ls", file=sys.stderr)
        return 130
    print(f"stopped - its conversation is kept: {engine.attach_command(sid, conf)}")
    if kill:
        try:
            r = s["carry"]("session", sid, kill, force=False, mine=None)
            lines, rc = engine.kill_report_lines(r, refused, "ccwho stop")
        except (Exception, KeyboardInterrupt) as err:
            stopped = isinstance(err, KeyboardInterrupt)
            what = "interrupted" if stopped else f"failed ({type(err).__name__})"
            said = ("nothing killed" if getattr(err, "ccwho_nothing_signalled", False)
                    else "some of its processes may have been signalled; run ccwho ps")
            print(f"ccwho stop: {what} - {said}", file=sys.stderr)
            return 130 if stopped else 1
        for line in lines:
            print(line)
        return rc
    # `claude stop` leaves what a session started with nohup running (S3)
    try:
        status = {}
        world = s["build"](mine=None, status=status)
        if status.get("trouble"):
            raise LookupError
        plan = engine.procs.kill_plan("session", sid, world)
    except KeyboardInterrupt:
        print(f"ccwho stop: interrupted - what it left running: run ccwho ps", file=sys.stderr)
        return 130
    except Exception:
        print("what it left running: run ccwho ps")
        return no if refused else 0
    # what it takes, and what it names apart (a helper, a shell, ...): all still run
    for e in plan["kill"] + [e for e in plan["spare"] if e.get("outside")]:
        print(f"still running: {e['pid']} {e.get('command') or ''} - ccwho kill {e['pid']}")
    for e in (e for e in plan["spare"] if not e.get("outside")):
        print(f"not killed: {e['pid']} {e.get('command') or ''} - {e.get('why') or ''}")
    if _not_known(plan):
        print("what it left running: not known - run ccwho ps")
    # --and-procs with a tree refused: as its dry run said, not all of it went
    return no if refused else 0


KEEP_MANIFESTS = 20


def should_autosave(last, now, interval):
    """True when a periodic job is due (the autosave log's daily trim).

    Fires the first time (last is None), and treats a backwards clock as due
    rather than never-due: an ntp step must not wedge the one file that makes an
    unplanned reboot survivable.
    """
    if not interval or interval <= 0:
        return False
    if last is None:
        return True
    return not (0 <= now - last < interval)


def prune_manifests(names, keep=KEEP_MANIFESTS):
    """Which manifests to delete. This tool exists because a disk filled up; it
    does not get to fill one. keep<=0 deletes NOTHING - fail safe, not empty."""
    if keep <= 0:
        return []
    found = sorted(n for n in (names or []) if n and engine._MANIFEST_NAME.match(n))
    return found[:-keep] if len(found) > keep else []


def ccwho_dir():
    """Under $HOME, never a temp dir: the whole point is to outlive the reboot."""
    return os.environ.get("CCWHO_DIR") or os.path.expanduser("~/.ccwho")


def usage_dir():
    return os.path.join(ccwho_dir(), "usage")


def labels_path():
    return os.path.join(ccwho_dir(), "accounts.json")


def prune_usage():
    """Readings older than they are kept (two weeks). Housekeeping: it never fails."""
    d = usage_dir()
    for name in usage.prune(d, time.time()):
        try:
            os.unlink(os.path.join(d, name))
        except OSError:
            pass


def statusline_claude(env):
    """(pid, auth) of the claude running this statusLine; (None, None) unless
    CLAUDE_PID names this process's own parent.

    Claude Code gives the statusLine no CLAUDE_CODE_OAUTH_TOKEN (#28): which
    account a token session spends is known only to its claude. The parent check
    is what makes the pid that claude, and not a stale or borrowed number. A
    statusLine wrapped in a script of its own is not confirmed, and is read as
    before. Never raises."""
    try:
        text = env.get("CLAUDE_PID", "")
        if not (text.isascii() and text.isdigit() and len(text) < 8):
            return None, None
        pid = int(text)
        if pid != os.getppid():
            return None, None
        return pid, engine.read_auth(pid)
    except Exception:             # noqa: BLE001 - the reading is still recorded
        return None, None


def statusline(argv):
    """Claude Code runs this in every session, on every status update, with the
    session's JSON on stdin. It records the usage it is handed and prints the
    session's status line. Whatever arrives, it exits 0: a statusLine that
    errors is noise in every session the user has open."""
    try:
        payload = json.loads(sys.stdin.read() or "null")
        sid = payload.get("session_id") if isinstance(payload, dict) else None
        d = usage_dir()
        path = os.path.join(d, f"{sid}.json")
        previous = None
        if isinstance(sid, str) and usage._SID.match(sid):
            try:
                with open(path) as fh:
                    previous = json.load(fh)
            except (OSError, ValueError):
                previous = None
        claude_pid, claude_auth = statusline_claude(os.environ)
        now = time.time()
        rec = usage.record(payload, os.environ, setup_home(), now, previous,
                           claude_pid=claude_pid, claude_auth=claude_auth)
        if rec is None:
            return 0
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
        # the account the session moved on from keeps its newest reading; one
        # it comes back to takes it back. Neither costs the session's own.
        kept, back = usage.retired(previous, rec, now), usage.taken_back(previous, rec)
        if back:
            try:
                with open(os.path.join(d, back)) as fh:
                    rec = usage.merge_kept(rec, json.load(fh), now)
            except (OSError, ValueError):
                pass
        try:
            if kept:
                write_atomic(os.path.join(d, kept[0]), json.dumps(kept[1]))
        except Exception:         # noqa: BLE001
            pass
        try:
            write_atomic(path, json.dumps(rec))
            if back:              # its reading is in the session's own file now
                os.remove(os.path.join(d, back))
        except Exception:         # noqa: BLE001 - a failed write still prints
            pass
        # D10: the session's own entry, in its own status bar
        text = usage.status_text(rec, time.time(), read_labels(), names=read_names())
        if text:
            print(text)
    except Exception:             # noqa: BLE001 - see the docstring
        pass
    return 0


# what each shown-log last recorded, so it logs changes only - per log: one key
# for the process skipped a second dir's log that had the same records
_SHOWN_LAST = {}


_CODEX_USAGE = {}                 # what each Codex rollout's tail said, while unchanged


def open_codex_threads(fleet):
    """The ids of the Codex threads a fleet says are open."""
    threads = (fleet if isinstance(fleet, dict) else {}).get("codex_threads") or []
    return [t["thread"] for t in threads if isinstance(t, dict) and isinstance(t.get("thread"), str)]


def usage_snapshot(rows, now=None, record=True, codex_threads=()):
    """What the list and the table show about usage: every account read in the
    last two weeks; `rows` (the live ones) say which account each row spends.
    Also logs what it shows (owner, 2026-09-25: the data that decides when an
    old window loses its pace arrow). Codex's usage is read a thread open or
    not (owner, 2026-10-03; it was only while one was open, D23): an open
    thread's id finds its rollout wherever its folder is."""
    now = time.time() if now is None else now
    # the module in sys.modules, not this file's handle: the live list imports
    # the runner once, and after its reload (or a failed one) sys.modules is
    # what holds the module to use
    u = sys.modules.get("ccwho_usage", usage)
    # the sessions whose own reading could not be read: "unreadable", not "no reading yet"
    bad = set()
    readings = (u.load_readings(usage_dir(), now, bad=bad) if hasattr(u, "account_error")
                else u.load_readings(usage_dir(), now))
    codex = None
    if hasattr(u, "codex_rows"):
        try:
            codex = u.codex_rows(engine.codex_home(), now, cache=_CODEX_USAGE,
                                 threads=list(codex_threads))
        except Exception:         # noqa: BLE001 - an odd rollout costs Codex's entry only
            codex = None
    labels = read_labels()
    # each session's claude now: a reading from an earlier one names no account
    # (a usage module from before stale_sessions takes no pids)
    pids = {r.get("sessionId"): r.get("pid") for r in rows or [] if r.get("sessionId")}
    snap = u.snapshot(readings, now, engine.live_ids(rows),
                      lambda: usage_facts(now, readings), labels,
                      **({"codex": codex} if codex else {}),
                      **({"pids": pids} if hasattr(u, "stale_sessions") else {}),
                      **({"bad": bad} if hasattr(u, "account_error") else {}))
    # only a snapshot over the whole fleet is recorded: a filtered `ls` leaves
    # the shared names and shown-log to the list
    if record:
        path = os.path.join(ccwho_dir(), "usage-shown.jsonl")
        _SHOWN_LAST[path] = u.append_shown(path, u.shown_records(snap),
                                           _SHOWN_LAST.get(path), now)
        _publish_names(u, snap, labels)
    return snap


NAMES_LOCK_SECONDS = 1.0      # a save waits this long for the names lock: the list never freezes


def names_lock_path():
    return os.path.join(ccwho_dir(), ".names.lock")


@contextlib.contextmanager
def _names_locked(wait=0.0):
    """One writer at a time of accounts.json and usage-names.json: a save (the
    list's, or `ccwho usage name`) and a scan's write of the names, in this
    process or another. Without it a scan that read the stored names before a
    save wrote the old names for the status bars after it, two writers of one
    process shared write_atomic's temp file, and of two saves at once one was
    lost (eng review 2026-10-12, R2). Yields True when the lock is had, False
    when another still held it after `wait` seconds: the caller then writes
    nothing. A scan does not wait - its next round writes; a save waits
    NAMES_LOCK_SECONDS, then says so. Nothing slow runs under it. A holder
    that dies lets go: the lock is the kernel's. Raises OSError when the lock
    file cannot be had at all."""
    os.makedirs(ccwho_dir(), exist_ok=True)
    fd = os.open(names_lock_path(), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        end, held = time.monotonic() + wait, False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
                break
            except BlockingIOError:     # another holds it
                if time.monotonic() >= end:
                    break
                time.sleep(0.02)
        yield held
    finally:
        os.close(fd)                    # closing it lets the lock go


def _publish_names(u, snap, labels):
    """The names this scan shows, for the status bars - from the stored names
    as they are NOW, under the names lock: a name saved since the scan read
    `labels` must not be written over with the old one (the status bars then
    kept the hash until the next scan - outside voice, 2026-10-12). The names
    never cost a scan its snapshot."""
    names = snap.get("names") or {}
    if not names:
        return                          # no account: no lock, and no dir made for one
    try:
        with _names_locked() as held:
            if not held:
                return                  # the next scan writes
            stored = read_labels()
            if stored != labels:
                names = u.short_names(snap.get("accounts") or [], stored)
            save_names(names)
    except Exception:                   # noqa: BLE001 - see the docstring
        pass


def names_path():
    return os.path.join(ccwho_dir(), "usage-names.json")


def save_names(names, drop=()):
    """The names the list uses, for the status bar: one name per account in
    both places, clashes and all. Written only when they change. `drop`: the
    accounts whose name is no longer known - a status bar then takes the
    stored name, or the account's own. False when they could not be written.
    Its callers hold the names lock."""
    old = read_names()
    merged = {k: v for k, v in dict(old, **names).items() if k not in drop}
    if merged == old:
        return True
    try:
        write_atomic(names_path(), json.dumps(merged))      # the lock made the dir
    except OSError:
        return False
    return True


def read_names():
    try:
        with open(names_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):   # RecursionError: nested too deep
        return {}


def with_usage(rows, fleet, record=True):
    """The fleet, with the usage snapshot the table draws. A usage failure is
    "unknown" and never costs the table its rows (eng E-D7)."""
    fleet = dict(fleet) if isinstance(fleet, dict) else {}
    try:
        fleet["usage"] = usage_snapshot(rows, record=record,
                                        codex_threads=open_codex_threads(fleet))
    except Exception:             # noqa: BLE001 - see the docstring
        fleet["usage"] = {"state": "unknown"}
    return fleet


def read_labels():
    """The stored names, for a scan: forgiving - a file that cannot be read is
    no name at all - and only the values that are text: a number or a list
    there (a file edited by hand) made every scan's snapshot raise, and the
    usage line said "unknown". A save reads strictly (_stored_labels)."""
    try:
        with open(labels_path()) as fh:
            data = json.load(fh)
    except (OSError, ValueError, RecursionError):   # RecursionError: nested too deep
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}


def _stored_labels():
    """(the stored names, None) for a save - or (None, why they cannot be
    read). Strict where read_labels forgives: a save that took a file it could
    not read for an empty one wrote back one name, and every other was lost."""
    path = labels_path()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}, None
    except (ValueError, RecursionError):        # RecursionError: nested too deep to be ours
        data = None
    except OSError as ex:
        return None, f"could not read {engine._tilde(path)}: {ex.strerror or ex} - not touched"
    if not isinstance(data, dict):
        return None, f"{engine._tilde(path)} is not valid JSON - not touched"
    return data, None


def name_account(aid, label, rows):
    """Give account `aid` the name `label` ("" removes it): the list's name
    box and `ccwho usage name` both come here. `rows`: the accounts on the
    line, as the caller shows them - never read here: the command's listing
    reads Codex's whole history, and Enter in the list must not.

    Under the names lock: the stored names are read strictly, the rules
    (usage.name_change) say what changes, accounts.json is written, and the
    names the status bars read (usage-names.json) with it - a status bar took
    a name only at the list's next scan, and kept the hash with no list open.

    Says what happened, never raises. `result`: "set", "removed", "same"
    (nothing to write), "refused" (a rule: `why`), "unreadable" (the stored
    names: `why`), "busy" (the lock: `why`) or "failed" (the write: `why`).
    `labels`: the stored names after it; `names`: what the accounts show;
    `names_saved`: False when only the status bars' copy could not be written."""
    out = {"result": "failed", "why": "", "aid": aid, "labels": None, "names": None,
           "names_saved": True}
    # the module in sys.modules, not this file's handle: see usage_snapshot
    u = sys.modules.get("ccwho_usage", usage)
    try:
        with _names_locked(NAMES_LOCK_SECONDS) as held:
            if not held:
                return dict(out, result="busy", why="could not save: the names files are in use")
            labels, why = _stored_labels()
            if labels is None:
                return dict(out, result="unreadable", why=why)
            result, value = u.name_change(label, aid, rows, labels)
            if result == "refused":
                return dict(out, result=result, why=value)
            if result != "same":
                labels = value
                try:
                    write_atomic(labels_path(), json.dumps(labels, indent=2))
                # an OSError's file name is a temp file's: not said. RecursionError:
                # a stored value nested too deep to write back (Python 3.12)
                except (OSError, RecursionError) as ex:
                    return dict(out, why=f"could not save: {getattr(ex, 'strerror', None) or ex}"
                                         " - nothing changed")
            # the status bars' copy also when nothing changed here: a name the
            # command stored before it wrote that copy left the hash in it
            known = {k: v for k, v in labels.items() if isinstance(v, str)}
            names = u.short_names(rows, known)
            # an account that left the line while its box was open has no row:
            # its old entry goes, and a status bar takes the stored name or its own
            drop = () if aid in names else (aid,)
            return dict(out, result=result, labels=labels, names=names,
                        names_saved=save_names(names, drop))
    except OSError as ex:               # the lock could not be had at all: its file, by name
        return dict(out, why=f"could not save: {ex.strerror or ex}"
                             f" ({engine._tilde(names_lock_path())}) - nothing changed")


# Compact at limit (#49): a setting, kept with the names in accounts.json and
# written as they are - under the names lock, a file it cannot read never
# touched. The list's accounts box sets it; a scan reads it.
COMPACT_KEY = "compact_at_limit"


def compact_at_limit():
    """Is Compact at limit on: true in accounts.json, and nothing else is. A
    file that cannot be read is off - forgiving, as a scan reads the names."""
    try:
        with open(labels_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, RecursionError):   # RecursionError: nested too deep
        return False
    return isinstance(data, dict) and data.get(COMPACT_KEY) is True


def set_compact_at_limit(on):
    """Turn Compact at limit on or off. Says what happened, never raises:
    "result" is "set", "same" (nothing to write), "unreadable" (the stored
    names: `why`), "busy" (the lock: `why`) or "failed" (the write: `why`);
    "on" is the setting after it."""
    on = bool(on)
    out = {"result": "failed", "why": "", "on": compact_at_limit()}
    try:
        with _names_locked(NAMES_LOCK_SECONDS) as held:
            if not held:
                return dict(out, result="busy", why="could not save: the names files are in use")
            labels, why = _stored_labels()
            if labels is None:
                return dict(out, result="unreadable", why=why)
            if (labels.get(COMPACT_KEY) is True) == on:
                return {"result": "same", "why": "", "on": on}
            new = {k: v for k, v in labels.items() if k != COMPACT_KEY}
            if on:
                new[COMPACT_KEY] = True
            try:
                write_atomic(labels_path(), json.dumps(new, indent=2))
            # as a name's save: never the temp file's name; RecursionError, a
            # stored value nested too deep to write back
            except (OSError, RecursionError) as ex:
                return dict(out, why=f"could not save: {getattr(ex, 'strerror', None) or ex}"
                                     " - nothing changed")
            return {"result": "set", "why": "", "on": on}
    except OSError as ex:               # the lock could not be had at all: its file, by name
        return dict(out, why=f"could not save: {ex.strerror or ex}"
                             f" ({engine._tilde(names_lock_path())}) - nothing changed")


def accounts(argv):
    """Usage per account, from what the sessions' statusLines recorded."""
    now = time.time()
    labels = read_labels()
    rows = usage.accounts(usage.load_readings(usage_dir(), now), now, labels)
    # --json names the sessions that spend each account now: a scan, first -
    # its open threads tell which spend a Codex limit
    listing = "--json" in argv and not (argv and argv[0] == "name")
    status, live, fleet = {}, [], {}
    if listing:
        live, fleet = scan(cache={}, status=status, samples=0)
    # Codex's limits too, a thread open or not: this is the whole listing (D20).
    # `threads` only after a scan: with no scan it knows no thread open, and []
    # would say none spends it
    try:
        rows += [dict({k: v for k, v in r.items() if k != "threads" or listing},
                      label=labels.get(r["id"]) or r["label"])
                 for r in usage.codex_rows(engine.codex_home(), now, every=True,
                                           threads=open_codex_threads(fleet))]
    except Exception:             # noqa: BLE001 - an odd rollout costs Codex's line only
        pass
    if argv and argv[0] == "name":
        if len(argv) != 3:
            print("usage: ccwho usage name <id> <label>", file=sys.stderr)
            return 2
        # the name `ccwho usage` prints ("ant:work", or "work") names its one
        # account; then an id, its prefix or its body
        said = _account_words(rows, labels)
        hits = ([aid for aid, tag in said.items() if argv[1] in (tag, tag.split(":", 1)[1])]
                or usage.matching_ids(argv[1], [r["id"] for r in rows]))
        if len(hits) != 1:
            print(f"ccwho usage: {argv[1]!r} matches {len(hits)} accounts" if hits else
                  f"ccwho usage: no account matches {argv[1]!r}",
                  "- `ccwho usage --json` lists the ids", file=sys.stderr)
            return 2 if hits else 1         # several: say more; none: not found
        aid = hits[0]
        done = name_account(aid, argv[2], rows)
        result, why = done["result"], done["why"]
        if result in ("set", "removed", "same"):
            print(f"{aid} -> {done['labels'][aid]}" if result == "set" else
                  f"{aid}: name removed" if result == "removed" else f"{aid}: no change")
            if not done["names_saved"]:
                print("ccwho usage: the status bars follow at the list's next scan",
                      file=sys.stderr)
            return 0
        # 2: the name breaks a rule; 4: the stored names could not be read;
        # 1: not saved
        print(f"ccwho usage: {why}{' - run it again' if result == 'busy' else ''}",
              file=sys.stderr)
        return {"refused": 2, "unreadable": 4}.get(result, 1)
    if "--json" in argv:
        return _accounts_json(rows, labels, live, fleet, status)
    if not rows:
        print("no usage recorded yet. Sessions record it through `ccwho statusline`,"
              " after their first reply.")
        return 0
    said = _account_words(rows, labels)
    for row in rows:
        print(usage.format_row(dict(row, label=said[row["id"]]), now))
    return 0


def _account_words(rows, labels):
    """id -> each account in the words of `ls`'s usage line and `ls --json`
    (D11): "ant:work", "oai:codex" - the login's email named it nowhere else.
    `ccwho usage` prints them, and `ccwho usage name` takes them back."""
    shown = usage.short_names(rows, labels)
    return {r["id"]: usage.account_tag(r.get("brand", "ant"), shown.get(r["id"]) or r["label"])
            for r in rows}


def _accounts_json(rows, labels, live, fleet, status):
    """`usage --json`: each account as a record names it - account, accountId,
    provider - its windows, `sessions` the live sessions that spend it now (the
    map `ls --json` reads), as references, and `seen` every session it was seen
    in. A Codex limit is no account: accountId null; its sessions are the open
    threads whose rollouts name it (E5). `live`, `fleet`, `status`: the scan."""
    lost = codex_unread(fleet)
    hole = ", and ".join(h for h in (
        not_read_whole(status), "the Codex threads could not be read" if lost else "") if h)
    snap = with_usage(live, fleet, record=False)["usage"]
    # null, not []: who spends it is not known - [] would say nobody does
    known = isinstance(snap, dict) and snap.get("state") == "ok"
    names = {sid: r.get("name") or "" for r in live for sid in engine.answers_for(r)}
    names.update({r["sessionId"]: "" for r in engine.codex_rows(fleet)})
    spends = {}
    for r in live:
        aid = usage.row_account(snap, r.get("sessionId", ""))["accountId"]
        if aid:
            spends.setdefault(aid, []).append(r["sessionId"])
    shown = usage.short_names(rows, labels)
    out = []
    for r in rows:
        oai = r.get("kind") == "codex"
        aid = r["id"]
        sids = (None if lost else r.get("threads") or []) if oai else (
            spends.get(aid, []) if known else None)
        out.append({"id": aid,
                    "account": (snap.get("names") or {}).get(aid) or shown.get(aid) or r["label"],
                    "accountId": None if oai else aid,
                    "provider": usage.PROVIDERS.get(r.get("brand", "ant"), r.get("brand")),
                    "kind": r.get("kind"), "email": r.get("email", ""),
                    "sessions": None if sids is None else
                    [{"sessionId": sid, "name": names.get(sid, "")} for sid in sids],
                    "seen": r.get("sessions"), "age": r.get("age"),
                    "five_hour": r.get("five_hour"), "seven_day": r.get("seven_day")})
    print(json.dumps(out, indent=2))
    return _ls_hole(hole, "usage")


def usage_roots():
    """(interactive config dirs, the others), for setup.

    The known roots go through the saved index, refreshed. Dirs only a running
    session names are scanned but NOT saved: the index drops every path it was
    not given, so saving them would rescan them on every later refresh.
    """
    try:
        dirs = engine.config_dirs_now()
    except Exception:             # noqa: BLE001 - ps unreadable: the known roots
        dirs = index.config_roots()
    dirs = [d for d in dirs if os.path.isdir(d)]
    known = set(index.config_roots())
    entries = list(fresh_index().values())
    extra = [d for d in dirs if d not in known]
    if extra:
        entries += list(index.update({}, index.transcripts(roots=extra)).values())
    return setup.interactive_roots(entries, dirs)


def usage_facts(now=None, readings=None):
    """What doctor says about usage. Read-only and cheap: the saved index as it
    is, and the settings files. A dir is reported when it is interactive, holds
    ccwho's statusLine, or was opted out."""
    now = time.time() if now is None else now
    dirs = []
    for d in index.config_roots():
        d = os.path.normpath(d)
        if d not in dirs and os.path.isdir(d):
            dirs.append(d)
    yes, _ = setup.interactive_roots(index.load(index_path()).values(), dirs)
    try:
        opted = {os.path.normpath(d) for d in
                 setup.parse_opt_out(_text_or_none(opt_out_path()))}
    except (OSError, ValueError):
        opted = set()
    roots = []
    for d in dirs:
        text, problem = read_settings(os.path.join(d, "settings.json"))
        state = "invalid" if problem else setup.statusline_state(text)
        if d in yes or state == "ours" or d in opted:
            roots.append({"root": d, "state": state, "opted_out": d in opted})
    if readings is None:
        readings = usage.load_readings(usage_dir(), now)
    newest = max((r["received_at"] for r in readings), default=None)
    return {"usage_roots": roots,
            "usage_newest_age": None if newest is None else max(0.0, now - newest),
            "skill_roots": [{"root": d, "states": skill_states(d)} for d in dirs if d in yes]}


def rex_used():
    """Does this person work in Rex? The list noted a window of it, or ccwho runs in it."""
    return os.path.exists(engine.terms.tabs_path()) or os.environ.get("TERM_PROGRAM") == "rex"


def rex_kept_path():
    return os.path.join(ccwho_dir(), "rex-resume-kept")


def rex_resumes(ask_rex=False):
    """Does Rex start Claude Code again itself after a restart: setup.rex_resume_state,
    "kept" when it does by your choice, "reload" when its server has not read that it
    must not. None: no Rex, not used, of no matter here, or not told. `ask_rex`: its server too, which
    takes longer than its config file."""
    rex = engine.terms.REX
    if not os.path.isfile(engine.terms.REX_CLI) or not engine.plain_loses_account()[0]:
        return None
    live = rex.resumes_claude() if ask_rex else None
    if live is None and not rex_used():
        return None
    state = setup.rex_resume_state(rex.config_says())
    if state in ("broken", "unknown"):
        state = {True: "on", False: "off"}.get(live)
    elif state == "off" and live:
        state = "reload"
    return "kept" if state == "on" and os.path.exists(rex_kept_path()) else state


REX_WHY = ("After a restart Rex starts every Claude Code session with plain `claude`,"
           " without the account token it had.")


def rex_setup(yes=False, ask=None, changed=None):
    """Turn Rex's own resume of Claude Code and Codex off, for a person who works in Rex
    and has a session on an account's token: shown and asked for, as the statusLine. Where
    ccwho cannot tell (engine.plain_loses_account) it only asks: --yes is no guess. Rex
    itself reads the new file first, beside the real one: one it cannot read is never put in place. A no is kept for --yes and doctor. `changed`, a list, is told of a file
    written. The exit code."""
    changed = [] if changed is None else changed
    ask = ask or _ask_tty
    rex, label = engine.terms.REX, f"{'Rex resume':<20}"
    # a test's home is no home of Rex's: its tool would name the real file
    if os.environ.get(TEST_HOME_VAR) or not os.path.isfile(engine.terms.REX_CLI):
        return 0
    live = rex.resumes_claude()
    if live is None and not rex_used():
        print(f"ok   {label} not used: no session seen in Rex yet")
        return 0
    said = rex.config_says()
    state = setup.rex_resume_state(said)
    states = {p: setup.rex_resume_state(said, p) for p in setup.REX_LINES}
    if os.environ.get("CODEX_HOME"):    # the autosave job does not have it, and saves no thread of it
        states.pop("codex")
    off = [p for p, its in states.items() if its == "on"]       # to turn off
    by_hand = "     To do it by hand, add this to Rex's config: " + "; ".join(
        setup.REX_LINES[p] for p, its in states.items() if its != "off")
    if state == "off":
        if live:
            print(f"note {label} the config says off, but Rex's server still starts Claude Code: run"
                  " rex config reload. If that does not help, it reads another config file")
            return 0
        if not off:
            print(f"ok   {label} off: ccwho starts the sessions after a restart")
            return 0
        if yes:                         # the line for Codex not there is a choice too
            print(f"ok   {label} off for Claude Code. Rex starts Codex - ccwho setup without --yes asks")
            return 0
    elif not any(engine.plain_loses_account()):       # a new machine: look at those that run now
        with contextlib.suppress(Exception):
            scan(cache={}, session_apps=False, samples=0)
    sure, unsure = engine.plain_loses_account() if state != "off" else (1, 0)
    if not (sure or unsure):
        print(f"ok   {label} left to Rex: plain claude reaches the account of every session it knows."
              " The list says when that changes")
        return 0
    if yes and not sure:
        print(f"note {label} left to Rex: ccwho does not know how {unsure} session(s) were started."
              " ccwho setup without --yes asks")
        return 0
    if state not in ("on", "off"):
        print(f"note {label} " + {
            "own": "left alone: your own rule in Rex's config starts Claude Code",
            "broken": "not changed: Rex's config has an error - see `rex config check`, then run ccwho setup again",
            }.get(state, "not changed: Rex did not say what is in its config"))
        print(by_hand)
        return 0
    path = said["path"]
    before, problem = read_settings(path)
    if problem:
        print(f"note {label} {path} {problem}\n{by_hand}")
        return 0
    if yes and os.path.exists(rex_kept_path()):
        print(f"ok   {label} on (your choice) - ccwho setup without --yes asks again")
        return 0
    new = setup.add_rex_resume(before, off)
    print(f"todo {label} stop Rex from starting {' and '.join(setup.REX_NAMES[p] for p in off)}, and nothing else:")
    print(setup.settings_diff(before, new, path), end="")
    if not yes:
        reply = ask("After a restart Rex can start Codex threads itself. Let ccwho start them, with the"
                    " model and the limits each had? [y/N] " if state == "off" else f"{REX_WHY}" + (
            f" ccwho does not know the start command of {unsure} session(s): it will hold those, and say how"
            " to start them." if unsure else "")
            + " Let ccwho start them instead, each with its own command"
            + (", and the Codex threads too" if "codex" in off else "") + "? [y/N] ")
        if reply is None:
            print("  not asked (no terminal) - run ccwho setup in a terminal to add it")
            return 0
        if not _said_yes(reply):
            try:
                os.makedirs(ccwho_dir(), exist_ok=True)
                write_atomic(rex_kept_path(), "")
            except OSError as ex:
                print(f"  not added - and that could not be kept ({ex.strerror}): ccwho setup asks again")
                return 1
            print("  on (your choice) - ccwho setup asks again")
            return 0
    with contextlib.suppress(OSError):
        os.unlink(rex_kept_path())
    why = _rex_reads(path, new, off)
    if why:
        print(f"  {path}: not written - {why}\n{by_hand}, where it fits. Then run: rex config reload")
        return 1
    if guarded_write(path, before, new, same=str.__eq__):
        return 1
    changed.append(path)
    trouble = rex.reload_config()
    if trouble == "down":
        print("  Rex reads it when it starts")
        return 0
    if trouble:
        print(f"  Rex did not read it ({trouble}) - run: rex config reload")
        return 1
    if rex.resumes_claude():
        print(f"  wrote {path}, but Rex's server reads another config file: it still starts Claude Code.\n{by_hand}")
        return 1
    print("  after a restart: ccwho restore --open, or o in the list")
    return 0


def _rex_reads(path, text, off):
    """Would this text at `path` do what it is for? "", or why not. Rex reads it from a
    file beside that one, where it finds the files that one requires."""
    trial = ""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, trial = tempfile.mkstemp(prefix=".ccwho-", suffix=".lua", dir=os.path.dirname(path))
        os.close(fd)
        with open(trial, "w", encoding="utf-8") as fh:
            fh.write(text)
        said = engine.terms.REX.config_says(trial)
        return ("" if all(setup.rex_resume_state(said, p) == "off" for p in off)
                else "Rex could not use it with that at its end")
    except OSError as ex:
        return f"cannot write in its folder ({ex.strerror or type(ex).__name__})"
    finally:
        with contextlib.suppress(OSError):
            os.unlink(trial)


def starts_facts(ask_rex=False):
    """What doctor says about the start words: the accounts seen, the history
    ccwho reads, and the words it has. Never raises. `ask_rex`: rex_resumes."""
    try:
        starts, d = engine.starts, engine.starts_dir()
        recs = starts.load(d).values()
        seen = starts.accounts(recs)
        path = None if starts.is_off(d) else engine.history_path()
        state = ("off" if starts.is_off(d) else "none" if not path or not os.path.isfile(path) else
                 "ok" if engine._start_history() is not None else "no-times")
        accounts = max(len(seen), len(read_names()))
        return {"accounts": accounts, "state": state,
                "path": engine._tilde(path) if path else "",
                "words": len({r["word"] for r in recs} - {"", "claude"}),
                "rex_resumes": rex_resumes(ask_rex)}
    except Exception:             # noqa: BLE001 - a doctor that dies is no use
        return None


def opt_out_path():
    return os.path.join(ccwho_dir(), "usage-opt-out")


def _text_or_none(path):
    """A file's text, or None when there is no file - unlike read_text, an
    empty settings.json and a missing one are different answers here."""
    try:
        with open(path, encoding="utf-8", newline="") as fh:      # its line ends as they are
            return fh.read()
    except FileNotFoundError:
        return None


def read_settings(path):
    """(text, problem) for a settings.json. A problem means: do not touch it."""
    if os.path.islink(path) and not os.path.exists(path):
        return None, "is a broken link - not touched"
    try:
        return _text_or_none(os.path.realpath(path)), ""
    except UnicodeDecodeError:
        return None, "is not valid UTF-8 - not touched"
    except OSError as ex:
        return None, f"cannot be read ({ex.strerror}) - not touched"


def _new_file_mode():
    """What open() would give a new file under the user's umask."""
    umask = os.umask(0)
    os.umask(umask)
    return 0o666 & ~umask


def _backup(path, text, mode):
    """Keep the text we replace, beside the file, never over an older backup:
    the first one holds what was there before ccwho ever touched it."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for n in range(1, 100):
        name = f"{path}.bak-ccwho-{stamp}" + (f"-{n}" if n > 1 else "")
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        except FileExistsError:
            continue
        try:
            try:
                os.fchmod(fd, mode)
                fh = os.fdopen(fd, "w", encoding="utf-8")
            except BaseException:
                os.close(fd)
                raise
            with fh:
                fh.write(text)
        except BaseException:
            # half a backup looks like the first one and holds the wrong text
            os.unlink(name)
            raise
        return name
    raise OSError("no free backup name")


def _ask_tty(prompt):
    """y/N on a terminal; None when nobody is there to answer."""
    if not sys.stdin.isatty():
        return None
    try:
        return input(prompt)
    except EOFError:
        return None


def _said_yes(reply):
    return (reply or "").strip().lower() in ("y", "yes")


def _same_json(a, b):
    return json.loads(a) == json.loads(b)


def guarded_write(path, before, new, same=_same_json):
    """Replace a settings file we read as `before` with `new`, or say why not.

    The file is read again first: another tool may have written it while we
    were asking, and writing over that is exactly the silent breakage doctor
    exists for. A symlinked file is written through its link, and the old text
    is kept beside it.
    """
    target = os.path.realpath(path)
    try:
        now = _text_or_none(target)
        mode = os.stat(target).st_mode & 0o777 if now is not None else _new_file_mode()
    except (OSError, ValueError) as ex:
        print(f"  {path}: cannot read it again ({ex}) - not written")
        return 1
    if now != before:
        print(f"  {path} changed while ccwho was asking - not written."
              " Run ccwho setup again.")
        return 1
    try:
        if before is not None:
            _backup(path, before, mode)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        write_atomic(target, new, mode=mode)
        with open(target, encoding="utf-8", newline="") as fh:
            ok = same(fh.read(), new)
    except (OSError, ValueError) as ex:
        print(f"  {path}: could not write it ({ex})")
        return 1
    if not ok:
        print(f"  {path}: read back different from what was written")
        return 1
    print(f"  wrote {path}")
    return 0


USAGE_WHY = "Without this, you won't get usage info."


def usage_setup(roots, skipped, yes=False, mode="", ask=None, ccwho=None, changed=None):
    """ccwho's statusLine in each interactive config dir, asked for dir by dir.

    It is only added where no statusLine is set, and a no is remembered for
    that dir: a later setup does not ask again, and --yes does not override it.
    mode "on" (--usage) forgets every no; mode "off" (--no-usage) says no for
    every dir and takes ccwho's own statusLine back out, with the same care.
    `changed`, a list, is told of each file written - a caller must not say
    "nothing to do" after it.
    """
    changed = [] if changed is None else changed
    ask = ask or _ask_tty
    command = setup.statusline_command(ccwho or ccwho_bin())
    # one spelling per dir: CLAUDE_CONFIG_DIR=/x/ and /x are the same dir
    roots = [os.path.normpath(r) for r in roots]
    skipped = [os.path.normpath(r) for r in skipped]
    try:
        opted = {os.path.normpath(d) for d in
                 setup.parse_opt_out(_text_or_none(opt_out_path()))}
    except (OSError, ValueError):
        opted = set()

    def remember():
        # written, and told, only when it changes: the same run twice has
        # nothing to do the second time (review 3 of slices 4-5)
        text = setup.render_opt_out(opted)
        try:
            same = _text_or_none(opt_out_path()) == text
        except (OSError, ValueError):       # damaged or unreadable: written again, as before
            same = False
        if same:
            return
        os.makedirs(ccwho_dir(), exist_ok=True)
        write_atomic(opt_out_path(), text)
        changed.append(opt_out_path())

    rc = 0
    if mode == "off":
        opted |= set(roots) | set(skipped)
        remember()
        still_on, unknown = [], []
        for root in list(roots) + list(skipped):
            path = os.path.join(root, "settings.json")
            before, problem = read_settings(path)
            if problem:
                # unknown content: it may hold ours, so "off" cannot be said
                print(f"  not checked: {path} {problem}")
                unknown.append(f"{path} {problem}")
                rc = 1
                continue
            new = setup.remove_statusline(before)
            if new is None:
                continue
            print(setup.settings_diff(before, new, path), end="")
            if yes or _said_yes(ask(f"Remove ccwho's statusLine from {path}? [y/N] ")):
                if guarded_write(path, before, new) == 0:
                    changed.append(path)
                    continue
                rc = 1
            still_on.append(path)
        if still_on:
            # Remembered as a no, but the statusLine is still there: saying "off"
            # here would be the false all-clear doctor exists to avoid.
            print("usage info: still on - ccwho's statusLine was not taken out of "
                  + ", ".join(still_on)
                  + " (answer y in a terminal, or add --yes, to take it out)")
        if unknown:
            # --yes cannot help here: the file itself has to be fixed first
            print("usage info: not known - fix, then run ccwho setup --no-usage again: "
                  + "; ".join(unknown))
        if not still_on and not unknown:
            print("usage info: off (ccwho setup --usage turns it back on)")
        return rc
    if mode == "on" and opted:
        opted = set()
        remember()

    wrote_any = False
    for root in skipped:
        print(f"note usage               skipped {root}: no interactive session there"
              " yet - run ccwho setup again after you use it")
    for root in roots:
        path = os.path.join(root, "settings.json")
        label = f"usage ({root})"
        before, problem = read_settings(path)
        if problem:
            print(f"note {label:<20} settings.json {problem}")
            continue
        state = setup.statusline_state(before)
        if state == "ours":
            print(f"ok   {label:<20} on")
        elif state == "other":
            print(f"note {label:<20} another statusLine is set - left alone,"
                  " so no usage info from this dir")
        elif state == "invalid":
            print(f"note {label:<20} settings.json is not valid JSON - not touched")
        elif root in opted:
            print(f"ok   {label:<20} off (your choice) - ccwho setup --usage turns it on")
        else:
            new = setup.add_statusline(before, command)
            print(f"todo {label:<20} add ccwho's statusLine:")
            print(setup.settings_diff(before, new, path), end="")
            if not yes:
                reply = ask(f"{USAGE_WHY} Add it to {path}? [y/N] ")
                if reply is None:
                    print("  not asked (no terminal) - run ccwho setup in a terminal to add it")
                    continue
                if not _said_yes(reply):
                    opted.add(root)
                    remember()
                    print("  off (your choice) - ccwho setup --usage turns it on")
                    continue
            written = guarded_write(path, before, new)
            rc |= written
            wrote_any = wrote_any or written == 0
            if written == 0:
                changed.append(path)
    if wrote_any:
        # measured 2026-09-25: after setup wrote ~/.claude/settings.json, 11 of
        # 11 sessions already running reported - they reload it, no restart
        print("  sessions report usage after their next reply")
    return rc


SKILLS_WHY = ("Sessions use these to find and ask each other."
              " Each new problem a session records costs it a small model step.")


def skill_path(root, name):
    return os.path.join(root, "skills", name, "SKILL.md")


def skill_states(root):
    """{skill: state} for doctor. A file it cannot read is not ccwho's to report on."""
    out = {}
    for name in setup.SKILL_NAMES:
        try:
            text = _text_or_none(skill_path(root, name))
            out[name] = setup.skill_state(text, setup.skill_text(name, _ccwho_for(text)))
        except (OSError, ValueError):
            out[name] = "other"
    return out


def _ccwho_for(skill):
    """The ccwho a skill file should name: the one it names, if that is this same
    program, else ccwho_bin(). A list that the hotkey opened has no `ccwho` on its
    PATH, so ccwho_bin() there is another spelling of the file that setup wrote."""
    named = setup.skill_command(skill)
    return named if named and os.path.realpath(named) == os.path.realpath(__file__) else ccwho_bin()


def skills_setup(roots, yes=False, ask=None, ccwho=None, changed=None):
    """The directory's two skills in each interactive config dir, shown and asked
    for dir by dir. As the statusLine: only a missing skill is added, and only
    ccwho's own is changed. A no is not remembered: one user, and doctor does not
    nag. `changed`, a list, is told of each file written. The exit code."""
    changed = [] if changed is None else changed
    ask = ask or _ask_tty
    ccwho = ccwho or ccwho_bin()
    rc = 0
    for root in roots:
        label = f"skills ({root})"
        todo, in_place = [], 0
        for name in setup.SKILL_NAMES:
            path = skill_path(root, name)
            wanted = setup.skill_text(name, ccwho)
            try:
                before = _text_or_none(path)
            except (OSError, ValueError) as e:
                print(f"note {label:<20} not checked: {path}: {type(e).__name__}")
                rc = 1
                continue
            state = setup.skill_state(before, wanted)
            if state == "other":
                print(f"note {label:<20} left as it is: ccwho did not write {path}")
            elif state == "current":
                in_place += 1
            else:
                todo.append((path, before, wanted))
        if in_place == len(setup.SKILL_NAMES):
            print(f"ok   {label:<20} on")
        if not todo:
            continue
        print(f"todo {label:<20} add ccwho's skills:")
        for path, before, wanted in todo:
            print(setup.settings_diff(before or "", wanted, path), end="")
        if not yes:
            reply = ask(f"{SKILLS_WHY} Add them to {root}? [y/N] ")
            if reply is None:
                print("  not asked (no terminal) - run ccwho setup in a terminal to add them")
                continue
            if not _said_yes(reply):
                print("  not added - ccwho setup offers them again")
                continue
        for path, _, wanted in todo:
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                write_atomic(path, wanted)
            except OSError as e:
                print(f"note {label:<20} not written: {path}: {e}")
                rc = 1
                continue
            changed.append(path)
    return rc


def restore_dir():
    return os.path.join(ccwho_dir(), "restore")


def temp_roots():
    """Where a cwd does not outlive the reboot a save is for. Some test runs
    put a whole claude session - its own CLAUDE_CONFIG_DIR - in $TMPDIR."""
    return [tempfile.gettempdir(), "/tmp", "/private/var/folders"]


def save_problem(row):
    """Why this live session is not worth saving, or "". Not saved: a session
    no restore could reopen, which is what every restore then showed as an error."""
    cwd = row.get("cwd", "") or ""
    roots = [os.path.realpath(r) for r in temp_roots()]
    if engine.in_temp_dir(os.path.realpath(cwd), roots) or engine.in_temp_dir(cwd, roots):
        return "cwd is in a temp dir"
    return resume_problem(row)


def save(argv):
    """Capture the live fleet so a reboot stops being a one-way door."""
    status = {}
    # no tab names from Terminal.app: a restore has no use for them (#30), and
    # the launchd job's ask would bring a prompt naming its python
    rows, fleet = scan(cache={}, status=status, session_apps=False, samples=0)
    if not status.get("source_ok", True):
        print("ccwho save: cannot reach `claude agents` - nothing written.", file=sys.stderr)
        print("  A save that cannot ask must not answer: an empty manifest would be",
              file=sys.stderr)
        print("  kept as the newest and would evict the record of what you had open.",
              file=sys.stderr)
        print("  Check that `claude` is on PATH for whoever ran this.", file=sys.stderr)
        return 4                            # could not tell
    panes = engine.terms.ITERM2.panes()
    boot = _boot_id()
    # iTerm2 not asked (None): keep the panes the last save knew - only a save of
    # this boot (a reboot gives its pids and ttys out again; a save from before
    # the boot was recorded may hold a pane copied by session id alone), and
    # only for the same process (manifest_from_rows)
    codex = [dict(r, codexHome=os.environ.get("CODEX_HOME", "")) for r in engine.codex_rows(fleet)]
    in_rex = any(r.get("terminal") == engine.terms.REX.key for r in rows + codex)
    unread = codex_unread(fleet)
    last = newest_manifest() if panes is None or in_rex or unread else {}
    before = ({e_.get("sessionId"): e_ for e_ in engine.saved_entries(last)
               if isinstance(e_.get("sessionId"), str)}
              if boot and last.get("boot") == boot else None)
    known = before if panes is None else None
    # ...and before that, the pane each iTerm2 session's own process names: no
    # Apple Event, so it holds while the gate is shut - on 2026-10-03 it was
    # shut for two days, and 9 of 12 sessions were saved with no pane. Only a
    # process on the tty its row shows: a daemon's session runs in a process
    # with the daemon starter's environment, shown by an attach elsewhere
    iterm_rows = [r for r in rows if r.get("pid") and r.get("terminal") == engine.terms.ITERM2.key]
    own_tty = ({str(pid): engine.terms.short_tty_full(tty)
                for pid, tty in engine.parse_tty_map(engine.tty_snapshot()).items()}
               if panes is None and iterm_rows else {})
    env_panes = ({str(r["pid"]): engine.read_iterm_pane(r["pid"]) for r in iterm_rows
                  if own_tty.get(str(r["pid"])) == engine.terms.short_tty_full(r.get("tty") or "")}
                 if panes is None else None)
    man = engine.manifest_from_rows(rows, why_not=save_problem, panes=panes, known=known,
                                    boot=boot, env_panes=env_panes, rex_known=before, codex=codex,
                                    rex_panes=engine.terms.REX.panes_by_tty() if in_rex else None)
    if unread:          # not known is not none: those of the last save of this boot stay
        man["codex"] = [e_ for e_ in (before or {}).values() if engine.is_codex(e_)]
    if man["count"] == 0 and not man["codex"]:
        # Writing this would only push a manifest that HAS something out of the
        # keep-20 window. Nothing to restore is not something to record.
        lost = man["skippedWhy"].get(engine.NO_TERMINAL)
        print("no restorable sessions - nothing written."
              + (f" Not saved: {lost} {engine.NO_TERMINAL}." if lost else ""))
        return 0
    out = _arg(argv, "--out", None)
    if not out:
        d = restore_dir()
        os.makedirs(d, exist_ok=True)
        out = os.path.join(d, engine.manifest_name())
    else:
        os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    # Atomic: a half-written manifest read after a reboot is worse than none, and
    # the reboot is exactly when a partial write would happen.
    tmp = out + ".tmp"
    try:
        with open(tmp, "w") as fh:
            json.dump(man, fh, indent=2)
        os.replace(tmp, out)
    except OSError as ex:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        print(f"ccwho save: could not write {out}: {ex}", file=sys.stderr)
        return 1
    d = os.path.dirname(out)
    try:
        for stale in prune_manifests(os.listdir(d)):
            os.unlink(os.path.join(d, stale))
    except OSError:
        pass                      # housekeeping never fails the save it follows
    prune_usage()
    why = man.get("skippedWhy") or {}
    note = (", %d not saved (%s)" % (man["skipped"], "; ".join(
        "%d %s" % (n, w) for w, n in sorted(why.items()))) if man["skipped"] else "")
    # the autosave log says when saves could not ask: on 2026-09-30 a save with
    # no panes was the last before a reboot, and nothing said so. Of iTerm2's
    # sessions only: a Terminal.app row never has a pane, and while iTerm2 does
    # not run, every save of a Terminal.app user is "not asked"
    in_iterm = [e_ for e_ in man["sessions"]
                if e_.get("terminal") == engine.terms.ITERM2.key or e_.get("pane")]
    if panes is None and in_iterm:
        found = sum(1 for e_ in in_iterm if e_.get("pane"))
        own = sum(1 for e_ in in_iterm
                  if e_.get("pane") and e_["pane"] == (env_panes or {}).get(str(e_.get("pid", ""))))
        print(f"iTerm2 not asked - found the pane of {found} of {len(in_iterm)} session(s):"
              f" {own} from their process, {found - own} from the last save")
    rex_rows = [e_ for e_ in man["sessions"] + man["codex"] if e_.get("terminal") == engine.terms.REX.key]
    found = sum(1 for e_ in rex_rows if e_.get("rexPane"))
    if found < len(rex_rows):
        print(f"Rex: found the pane of {found} of {len(rex_rows)} session(s)")
    print(f"saved {man['count']} session(s)"
          + (f" and {len(man['codex'])} Codex thread(s)" if man["codex"] else "") + f"{note} -> {out}")
    if unread:
        print(CODEX_UNREAD + (": kept those of the last save" if man["codex"] else ": none saved"))
    print("after the reboot:  ccwho restore        (add --open to reopen them)")
    return 0


def list_manifests():
    """The saved manifests, oldest first, with what each one holds.

    Reads only - it is the picker for --from, and a picker that could launch
    something would be the same mistake --check was written to avoid.
    """
    names = manifest_names()
    if not names:
        print("ccwho restore: nothing saved yet - run `ccwho save` BEFORE you reboot.",
              file=sys.stderr)
        return 1
    d = restore_dir()
    print("%d manifest(s) in %s" % (len(names), d))
    for i, n in enumerate(names, 1):
        try:
            with open(os.path.join(d, n)) as fh:
                man = json.load(fh)
            count = len(engine.saved_entries(man))
        except (OSError, ValueError, RecursionError):
            count = -1
        held = "unreadable" if count < 0 else "%2d session%s" % (count, "" if count == 1 else "s")
        tag = "   <- newest, the one a bare `ccwho restore` reads" if n == names[-1] else ""
        print("  %2d. %s  %s%s" % (i, n, held, tag))
    print("\nread one:  ccwho restore --from %s" % os.path.join(d, names[-1]))
    return 0


def newest_manifest():
    """The last saved fleet, or {}. Never raises: the screen asks this to decide
    whether to offer a reopen at all."""
    d = restore_dir()
    try:
        names = os.listdir(d)
    except OSError:
        return {}
    newest = engine.newest_manifest(names)
    if not newest:
        return {}
    try:
        with open(os.path.join(d, newest)) as fh:
            man = json.load(fh)
    except (OSError, ValueError, RecursionError):
        return {}
    return man if isinstance(man, dict) else {}


def booted_at():
    """When the Mac last started, or None (engine.booted_at)."""
    return engine.booted_at()


def save_points(live_ids=()):
    """Every save, newest first, for the `o` menu - each with its path, what it
    holds, how much of it runs now, and the mark on the last one before the
    restart. A save it cannot read is listed as unreadable; no restore dir is
    no saves. A dir it cannot read raises: [] would say "nothing saved"."""
    d = restore_dir()
    try:
        names = os.listdir(d)
    except FileNotFoundError:
        return []
    saves = []
    # the name first: anything else in there - a FIFO, a big file - is never read
    for n in (n for n in names if engine._MANIFEST_NAME.match(n)):
        try:
            with open(os.path.join(d, n)) as fh:
                man = json.load(fh)
        except (OSError, ValueError, RecursionError):
            man = None
        saves.append((n, man if isinstance(man, dict) else None))
    booted = booted_at()
    points = engine.save_points(saves, live_ids=live_ids, booted=booted)
    for p in points:
        p["path"], p["booted"] = os.path.join(d, p["name"]), booted
    return points


_REOPENING = threading.Lock()


def reopen_saved(path=None, report=None):
    """What `o` in the list does: the same restore the command line runs, on
    the save chosen in its menu (the newest when none is named).

    Not a second implementation - every guard that stops a bulk reopen forking
    live conversations lives in restore(), and one of those written twice is
    one of them wrong.

    One at a time: its output is taken by swapping the process's stdout, and
    the list runs it in a thread - two at once mixed their lines and left
    stdout on a buffer.

    report: a dict, given "iterm_windows" - the sessions the save restored says
    were in iTerm2 that went to a new window, not a pane iTerm2 restored
    (restore() counts them): the list keeps its line on screen until a key is
    pressed.
    """
    if not _REOPENING.acquire(blocking=False):
        return "a reopen is already running - wait for it to finish"
    try:
        return _reopen_saved(path, report)
    finally:
        _REOPENING.release()


def reopen_ended(session_id):
    """What Enter does on an ended session the list's search found: `ccwho open`
    on it, the session index standing in for a save (open_session's from_index).
    Not a second implementation: running again, it is gone to, not forked; a
    launch already made is held. One line, in the list's words - what it did, or
    why it did not. One at a time with `o`: both take the process's stdout."""
    if not _REOPENING.acquire(blocking=False):
        return "a reopen is already running - wait for it to finish"
    try:
        out = _OneLinePerWrite()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = open_session([session_id], from_index=True)
    finally:
        _REOPENING.release()
    lines = [l for l in out.getvalue().splitlines() if l.strip()]
    # what it did is its last line; why it did not, its first - the advice after
    # it ("Check that `claude` is on PATH") is not the reason
    said = (lines[-1] if not rc else lines[0]) if lines else ""
    said = said.removeprefix("ccwho open: ")      # its every line names open
    return said or ("reopened it" if not rc else "could not reopen it")


def _restore_failed(failed, opened=0):
    """What a restore says of the launches that did not run, last - the list's
    `o` shows only the last line: one line, then, when there is more than one
    thing to say (another app's windows opened, or two apps failed)."""
    if not failed:
        return
    if len(failed) == 1 and not opened:
        print(f"ccwho restore: {failed[0]}", file=sys.stderr)
        return
    lead = f"{RESTORE_PART} {opened} session(s), but " if opened else ""
    print(f"ccwho restore: {lead}" + "; and ".join(failed), file=sys.stderr)


RESTORE_PART = "reopened"     # the lead of a restore that reopened some: `o` says it as it is


def _where_they_went(text):
    """`o`'s count, the panes first: "reopened 11: 10 in their panes, 1 new
    window", "reopened 11: all in their panes", "reopened 11: all in new
    windows" - or "" when the restore printed no count. A reopen that missed
    the panes iTerm2 restored must not read like one that filled them, and the
    list's header is one line: short, the panes first (2026-09-30)."""
    filled = sum(int(n) for n in re.findall(
        r"^filled (\d+) pane\(s\) (?:iTerm2|Rex) restored\.$", text, re.M))
    opened = sum(int(n) for n in re.findall(
        r"^opened (\d+) window\(s\)\. each is at its project, resuming its own session\.$",
        text, re.M))
    if not filled and not opened:
        return ""
    if filled + opened == 1:
        where = "in its pane" if filled else "in a new window"
    elif not opened:
        where = "all in their panes"
    elif not filled:
        where = "all in new windows"
    else:
        where = f"{filled} in their panes, {opened} new window{'' if opened == 1 else 's'}"
    return f"reopened {filled + opened}: {where}"


def _iterm_windows(text):
    """The iTerm2 sessions a restore put in a new window, as restore() counts
    them: of the sessions the save restored says were in iTerm2, by a launch
    that ran.
    Terminal.app's sessions always get a window, and one in no app ccwho knows
    was never in an iTerm2 pane. Matched as the whole line: a project name in
    another line may say anything (review 1 of carry-panes)."""
    return sum(int(n) for n in re.findall(
        r"^(\d+) iTerm2 session\(s\) had no restored pane to go back into"
        r" - each is in a new window\.$", text, re.M))


class _OneLinePerWrite(io.StringIO):
    """restore()'s output as `o` reads it: one line per print or write. A line
    break inside what one call writes - a folder name, ccwho's own dir in a
    path, an error's text - becomes "?", so no text from a file or the
    environment makes a line of its own that `o` would count; the newline that
    ends the call stays (reviews 2-7 of carry-panes). print(a, b) writes a and
    b on calls of their own, so a break at the end of a stays: restore prints
    one text per print."""

    def write(self, text):
        body, end = (text[:-1], "\n") if text.endswith("\n") else (text, "")
        return super().write(_one_line(body) + end)


CODEX_LEFT, NOT_SAVED = "not started: ", "not in this save: "       # how restore's lines begin
CODEX_NOT_STARTED = "Codex thread(s) not started"


def _reopen_saved(path, report=None):
    out = _OneLinePerWrite()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        rc = restore(["--open"] + (["--from", path] if path else []))
    text = out.getvalue()
    if report is not None:
        report["iterm_windows"] = _iterm_windows(text)
    lost = re.search(rf"^{NOT_SAVED}(\d+) ", text, re.M)
    return _what_reopened(path, text, rc) + (
        f". {lost.group(1)} Codex thread(s) are not in it - codex resume finds them" if lost else "")


def _what_reopened(path, text, rc):
    """A restore's output as the one line `o` shows."""
    if rc:
        tail = [l for l in text.splitlines() if l.strip()]
        last = (tail[-1] if tail else "see `ccwho restore --open`").removeprefix("ccwho restore: ")
        if last.startswith(f"{RESTORE_PART} "):
            # in part: what else there is to say, as a whole success says it
            # (review 3 of slices 2-3)
            head, _, why = last.partition(", but ")
            return f"{_where_they_went(text) or head}{_restore_counts(text)}, but {why}"
        if MAY_STILL_RUN in last or CUT_OFF in last:
            return last                     # not failed: not answered
        return "could not reopen: " + last
    m = re.search(r"^(all \d+ session\(s\)) in that manifest (are already running or starting)\.$",
                  text, re.M)
    if m:
        return f"{m.group(1)} in that save {m.group(2)}"
    m = re.search(r"^(nothing to reopen in a window: \d+ ran in Claude Desktop or a program"
                  r"(?:, \d+ already running or starting)?)\.$", text, re.M)
    if m:
        return m.group(1)
    m = re.search(r"^(nothing reopened: \d+ " + re.escape(CODEX_NOT_STARTED) + r".*)\.$", text, re.M)
    if m:
        return f"{m.group(1)} - ccwho restore --open says why"
    m = re.search(r"^(nothing reopened: \d+ held(?:, \d+ [a-zA-Z ]+)*)\.$", text, re.M)
    if m:
        return f"{m.group(1)} - ccwho restore says what starts each"
    said = (_where_they_went(text)
            or ("reopened that save" if path else "reopened the last save"))
    return said + _restore_counts(text)


def _restore_counts(text):
    """What a restore's output says of the sessions it did not open - left
    out, still waiting, held, blocked, changed - in the words `o` shows."""
    left = sum(1 for l in text.splitlines() if l.startswith("ccwho restore: not reopening"))
    away = sum(1 for l in text.splitlines() if l.startswith("not reopened: "))
    codex = sum(1 for l in text.splitlines() if l.startswith(CODEX_LEFT))
    kept = sum(1 for l in text.splitlines() if l.startswith("held: "))
    waiting = sum(1 for l in text.splitlines() if l.startswith("ccwho restore: still waiting on"))
    held = sum(1 for l in text.splitlines() if l.startswith("ccwho restore: holding"))
    blocked = sum(1 for l in text.splitlines() if l.startswith("ccwho restore: blocked"))
    changed = sum(1 for l in text.splitlines() if l.startswith("ccwho restore: changed"))
    to_app = re.findall(r"^ccwho restore: left to (\S+?): ", text, re.M)
    # the advice comes from restore's own words, which end its own lines: a
    # session's name earlier in a line - a folder name - may say anything (review 4)
    lines = text.splitlines()
    cut = [re.search(re.escape(CUT_OFF) + r" (\S+) quit; try again in (\d+) s$", l)
           for l in lines if l.startswith("ccwho restore: holding")]
    wait = max((int(m.group(2)) for m in cut if m), default=0)
    # the app the lines name - each launch's own - or all of them in one word
    named = {m.group(1) for m in (re.search(r"restart (\S+?)[;.,]?$", l) for l in lines
                                  if l.startswith("ccwho restore: still waiting on")) if m}
    restart = next(iter(named)) if len(named) == 1 else "the terminal app"
    quit_ = {m.group(1) for m in cut if m}
    gone = next(iter(quit_)) if len(quit_) == 1 else "the terminal app"
    return ((f", {away} not reopened - Claude Desktop or a program ran"
             f" {'it' if away == 1 else 'them'}" if away else "")
            + (f", {codex} {CODEX_NOT_STARTED} - ccwho restore --open says why" if codex else "")
            + (f", {left} left out - they could not resume" if left else "")
            + (f", {kept} held - ccwho restore says what starts {'it' if kept == 1 else 'each'}"
               if kept else "")
            + (f", {waiting} still waiting on an earlier launch - restart {restart} if they"
               " do not appear" if waiting else "")
            + (f", {held} {CUT_OFF} {gone} quit - try again in {wait} s" if held else "")
            + (f", {blocked} blocked - a claim file that cannot be read" if blocked else "")
            + (f", {changed} changed since the list was read - run it again" if changed else "")
            + (f", {len(to_app)} left to {to_app[0]} - "
               + ("open Rex, then " if re.search(r" - open Rex, then try again in \d+ s$", text, re.M) else "")
               + "run it again in a minute if"
               f" {'it does' if len(to_app) == 1 else 'they do'} not appear" if to_app else ""))


def _one_line(text):
    """Text that restore prints into one of its lines - a reason that holds a
    path, a project name - kept on that line: `o` reads restore's lines one by
    one, and a line break in a folder name would make a line of its own. Every
    break splitlines() knows: printable() takes \r, \v, \f, \x1c-\x1e and \x85,
    this \n, U+2028 and U+2029 (reviews 2 and 3 of carry-panes). Nothing that
    starts an escape sequence either."""
    return re.sub(r"[\n\u2028\u2029]", "?", engine.procs.printable(str(text)))


def _named(entry):
    """A saved session as restore's lines name it: its project, else its id -
    as --check names it (engine.saved_name)."""
    return _one_line(engine.saved_name(entry))


def restore(argv):
    """Read the manifest back: what was open, what it was about, how to reopen it.
    One mode at a time - --open, --check or --list - with no order among them
    to know; --list lists every save, so it names none (--from) and prints no
    colour or link."""
    path = _arg(argv, "--from", None)
    if "--from" in argv:                    # its path is no mode: --from=--open
        at = argv.index("--from")
        argv = argv[:at] + argv[at + 2:]
    named, plain = path, "--plain" in argv
    if plain and "--open" not in argv:
        print("ccwho restore: --plain goes with --open", file=sys.stderr)
        print(COMMAND_TAKES["restore"][3], file=sys.stderr)
        return 2
    argv = [a for a in argv if a != "--plain"]
    modes = [m for m in ("--open", "--check", "--list", "--windows") if m in argv]
    extra = [a for a in argv if a != "--list"]
    if len(modes) > 1 or ("--list" in argv and (path is not None or extra)):
        print("ccwho restore: " + (f"{' and '.join(modes)} - one at a time" if len(modes) > 1
                                   else "--list lists every save; --from names one - not both"
                                   if path is not None else
                                   f"--list lists every save - it takes no {extra[0]}"),
              file=sys.stderr)
        print(COMMAND_TAKES["restore"][3], file=sys.stderr)
        return 2
    if "--list" in argv:
        return list_manifests()
    if "--windows" in argv:
        if path is not None:
            print("ccwho restore: --windows opens the Rex windows the list noted - it takes no --from",
                  file=sys.stderr)
            return 2
        opened, why = rex_windows_back()
        if opened or not why:
            print(f"opened {opened} Rex window(s) again" if opened else "no Rex window to open again")
        if why:
            print(f"ccwho restore: {why}", file=sys.stderr)
        return 1 if why else 0
    if not path:
        d = restore_dir()
        try:
            names = os.listdir(d)
        except OSError:
            names = []
        newest = engine.newest_manifest(names)
        if not newest:
            print("ccwho restore: nothing saved yet - run `ccwho save` BEFORE you reboot.",
                  file=sys.stderr)
            return 1
        path = os.path.join(d, newest)

    try:
        with open(path) as fh:
            man = json.load(fh)
    except (OSError, ValueError, RecursionError) as ex:
        # the type only: the list's `o` shows this line, and an error's text can
        # hold a path
        print(f"ccwho restore: cannot read {_one_line(path)} ({type(ex).__name__})",
              file=sys.stderr)
        return 4                            # could not tell

    if "--check" in argv:
        # A check must never launch anything: --check with --open is refused
        # above (one mode at a time). Answering "would this work?" cannot be the
        # thing that opens seventeen windows.
        # what --open does with each saved session (engine.sort_saved, by
        # engine.check_manifest): one it leaves where it ran is named as --open
        # names it, and not checked (the owner, 2026-10-06)
        ok, problems, away, ready = engine.check_manifest(man, resume_problem)
        ran = [pair for pair in away if engine.no_window(pair[0])]
        for e_, why in away:
            if (e_, why) in ran:
                print(f"not reopened: {_named(e_)} - {why}. To open it in a window:"
                      f" ccwho open {_one_line(e_.get('sessionId', ''))}")
            else:
                print(f"held: {_named(e_)} - {_one_line(why)}")
        if len(ran) < len(away):
            print(engine.held_too(named))
        if away and ok and not ready:
            print(f"nothing to reopen in a window: {len(away)} ran in Claude Desktop"
                  " or a program." if len(ran) == len(away) else
                  f"nothing to reopen: {len(away) - len(ran)} held"
                  + (f", {len(ran)} ran in Claude Desktop or a program" if ran else "") + ".")
            return 0
        n = len(engine.first_entries(engine.saved_entries(man))) - len(away)
        # a pane id is iTerm2's: one on another app's record is nothing to
        # count - told by the record alone, with no look for the app. Only the
        # panes --open could fill: of the sessions it would reopen
        saved = {e_.get("pane") for e_ in ready
                 if isinstance(e_.get("pane"), str) and e_.get("pane")
                 and _record_key(e_) == engine.terms.ITERM2.key}
        if saved:
            # asked only of a manifest that names panes: nothing else to count
            live = {p["pane"] for p in engine.terms.ITERM2.panes(direct=True).values()}
            print(f"iTerm2 has {len(saved & live)} of {len(saved)} saved panes open now.")
        saved = {e_["rexPane"] for e_ in ready if isinstance(e_.get("rexPane"), str) and e_["rexPane"]}
        if saved:
            there = engine.terms.REX.panes_by_tty()
            print("Rex did not say which of its panes are open now." if there is None else
                  f"Rex has {len(saved & {p['pane'] for p in there.values()})} of {len(saved)}"
                  " saved panes open now.")
        if ok:
            print(f"restorable: {n} session(s) in {path}")
            print("every cwd exists, every transcript is on disk, every resume line builds.")
            return 0
        print(f"ccwho restore: NOT fully restorable: {len(problems)} of {n} session(s) in {path}",
              file=sys.stderr)
        for who, why in problems:
            print(f"  {_one_line(who)}: {_one_line(why)}", file=sys.stderr)
        return 1

    if "--open" in argv:
        # Bulk reopen is the worst place to be blind: "open everything in this
        # manifest" run while some of it is still up starts a second process on
        # each live transcript. Every entry goes through the same guard a single
        # click does, and an unreadable fleet opens nothing at all.
        # --plain is the person's word, never the file's
        entries = [dict({k: v for k, v in e_.items() if k != "_plain"}, **({"_plain": True} if plain else {}))
                   for e_ in engine.saved_entries(man)]
        status = {}
        live, fleet = scan(cache={}, status=status, samples=0)
        live = live + engine.codex_rows(fleet)
        source_ok = status.get("source_ok", False)
        if not source_ok:
            print("ccwho restore: cannot read the live session list - not reopening"
                  " anything.", file=sys.stderr)
            print("  Reopening a session that is still running forks its conversation,"
                  " and here it would be every one of them.", file=sys.stderr)
            return 4                        # could not tell
        openable, running, unusable, starting = [], [], [], []
        gone, windowless, on_hold, codex_left = [], [], [], []
        unread = codex_unread(fleet)
        # why_held's reasons -> the entries held for each (the rest: starting)
        held = {"old list": [], "newer": [], "unreadable": [], "unresolved": [], "sending": [],
                "cut off": []}
        # from the first claim to its send, any way out - a return, an error
        # sorting the entries or in the pane lookup - lets go of what this
        # call claimed and did not send (a launch keeps what it sent)
        sent = set()
        try:
            # one process table for the claims, when one needs it - taken again
            # for a claim newer than it (_tables)
            tables = _tables()
            # one process per transcript, however the manifest got two - and
            # --check takes them the same way
            for e_ in engine.first_entries(entries):
                sid = e_.get("sessionId", "")
                action, said = engine.resolve_open(sid, live, [e_], source_ok=True)
                if unread and engine.is_codex(e_):
                    gone.append((e_, CODEX_UNREAD))
                elif action == "program" and engine.is_codex(e_):
                    codex_left.append((e_, said))       # it may run, or may not
                elif action in ("jump", "attach", "program"):
                    running.append((e_, action))
                elif action in ("resume", "held"):
                    # as --check sorts it (engine.sort_saved)
                    kind, why = engine.sort_saved(e_, resume_problem)
                    if kind == "held":
                        on_hold.append((e_, why))         # what starts it is not known
                    elif kind == "left":
                        windowless.append((e_, why))      # no window to put back (choice A)
                    elif kind != "open":
                        gone.append((e_, why))    # checked BEFORE the claim: not opening it
                    elif claim_launch(sid, decided_at=status.get("seen_at"), refresh=tables,
                                      decided_mono=status.get("seen_mono")):
                        if sid in _unrecorded():
                            # its claim could not be written: none of this
                            # restore will be sent - ask no app anything
                            print(f"ccwho restore: {_not_recorded([sid])}", file=sys.stderr)
                            return 1
                        openable.append(e_)
                    else:
                        reason, left = why_held(sid)
                        held.get(reason, starting).append((e_, left))
                else:
                    unusable.append(e_)   # no resume line builds from it - say so, don't drop it
            for e_, action in running:
                if action == "program":         # running, but nothing of yours to open
                    print(f"a program runs it: {_named(e_)}")
                    continue
                print(f"already open: {_named(e_)}"
                      f" - focus it with `ccwho open {e_.get('sessionId', '')}`")
            for e_, why in codex_left:
                print(f"{CODEX_LEFT}{_named(e_)} - {why}")
            for e_, _ in starting:
                print(f"already starting: {_named(e_)}"
                      " - another ccwho is opening it")
            for e_, away in windowless:
                print(f"not reopened: {_named(e_)} - {away}. To open it in a window:"
                      f" ccwho open {_one_line(e_.get('sessionId', ''))}")
            for e_, why in on_hold:
                print(f"held: {_named(e_)} - {_one_line(why)}")
            if on_hold:
                print(engine.held_too(named))
            why_not = man.get("skippedWhy") if isinstance(man, dict) else None
            lost = why_not.get(engine.NO_TERMINAL) if isinstance(why_not, dict) else None
            if lost:
                print(f"{NOT_SAVED}{_one_line(str(lost))} {engine.NO_TERMINAL} - find each with codex resume")
            for e_, why in gone:
                print(f"ccwho restore: not reopening {_named(e_)}"
                      f" - {_one_line(why)}", file=sys.stderr)
            for e_ in unusable:
                print(f"ccwho restore: cannot be reopened from this manifest: {_named(e_)}",
                      file=sys.stderr)
            # each line leads with a word the list's `o` counts it by
            for reason, lead in (("unresolved", "still waiting on"), ("sending", "still waiting on"),
                                 ("cut off", "holding"),
                                 ("unreadable", "blocked"), ("newer", "changed")):
                for e_, left in held[reason]:
                    print(f"ccwho restore: {lead} {_named(e_)}"
                          f" - {_why_text(reason, e_.get('sessionId', ''), left)}", file=sys.stderr)
            if held["old list"]:
                print(f"ccwho restore: {OLD_LIST}.", file=sys.stderr)
                return 1
            waiting = (held["unresolved"] or held["sending"] or held["cut off"] or held["unreadable"]
                       or held["newer"])
            # each in the app it was in (D6): one launch an app, iTerm2's first.
            # One terms module for all of it: the list's collect thread may
            # hot-reload it meanwhile, into new App objects - apps are told
            # apart by key (review 2 of slices 2-3: an `is` sent a fork)
            terms = engine.terms
            # as `ccwho open` picks (window_app): the newest saved record that
            # names an app, then this one's (a --from outside the saves), then
            # where you are
            installed = _installed_once()
            known, groups, here = known_apps(installed), {}, None
            for e_ in openable:
                app = known.get(e_.get("sessionId", "")) or _record_app(e_, installed)
                # by key, in this restore's module: a reload may have made one
                # this module does not know - where you are, then
                app = terms.app_of({"terminal": app.key}) if app is not None else None
                if app is None:
                    if here is None:    # where you are: once a batch, on its one table
                        here = terms.default_app(os.environ, lambda: tables()[0], installed,
                                                 by_tool=True)
                    app = here
                groups.setdefault(app.key, []).append(e_)
            # what Rex may still resume itself is left to it, its claim let go
            for app in terms.APPS:
                why = terms.resuming(app, status.get("seen_at")) if app.key in groups else ""
                for e_ in groups.pop(app.key) if why else ():
                    waiting = True
                    print(f"ccwho restore: left to {terms.REX.label}: {_named(e_)} - {why}", file=sys.stderr)
            iterm = terms.ITERM2
            fill = {}
            in_iterm = groups.get(iterm.key, [])
            if in_iterm and any(e_.get("pane") or e_.get("tabTitle") for e_ in in_iterm):
                # the panes iTerm2 restored: resume each session where it was
                # (it gets a window anyway: the ask may start it, as it did)
                fill = engine.match_panes(in_iterm, iterm.panes(direct=True, may_start=True),
                                          engine.idle_snapshot(), saved=entries)
            in_rex, rex_fill = groups.get(terms.REX.key, []), {}
            if any(e_.get("rexPane") for e_ in in_rex):
                # asked before ps: a program started in between is seen by it
                there = terms.REX.panes_by_tty()
                rex_fill = engine.match_rex_panes(in_rex, there, engine.idle_snapshot() if there else (), entries)
            launches = []
            for app in terms.APPS:
                group = groups.get(app.key, [])
                if app.by_tool:
                    items = [(e_.get("sessionId", ""), line) for e_ in group
                             for line in [engine.restore_command(e_)] if line]
                    if items:
                        launches.append((app, group, items, sum(
                            1 for sid, _l in items if app.key != terms.REX.key or sid not in rex_fill)))
                    continue
                script = engine.open_script(app, group, fill=fill if app.key == iterm.key else None)
                if script:
                    windows = sum(1 for e_ in group if engine.restore_command(e_)
                                  and not fill.get(e_.get("sessionId", "")))
                    launches.append((app, group, script, windows))
            if not launches and codex_left and not (unusable or gone or waiting):
                more = [f"{n} {what}" for n, what in (
                    (len(on_hold), "held"), (len(windowless), "ran in Claude Desktop or a program"),
                    (len(running) + len(starting), "already running or starting")) if n]
                print(", ".join([f"nothing reopened: {len(codex_left)} {CODEX_NOT_STARTED}"] + more) + ".")
                return 0
            if not launches and on_hold and not (unusable or gone or waiting):
                more = [f"{len(windowless)} ran in Claude Desktop or a program"] if windowless else []
                more += ([f"{len(running) + len(starting)} already running or starting"]
                         if running or starting else [])
                print(", ".join([f"nothing reopened: {len(on_hold)} held"] + more) + ".")
                return 0
            if not launches and windowless and not (unusable or gone or waiting):
                live_ = len(running) + len(starting)
                print(f"nothing to reopen in a window: {len(windowless)} ran in Claude Desktop"
                      " or a program"
                      + (f", {live_} already running or starting" if live_ else "") + ".")
                return 0
            if not launches and (running or starting) and not (unusable or gone or waiting):
                print(f"all {len(running) + len(starting)} session(s) in that manifest"
                      " are already running or starting.")
                return 0
            if not launches and waiting:
                return 1                  # said above, last: the list's `o` shows that line
            if not launches:
                print("ccwho restore: nothing in that manifest can be reopened", file=sys.stderr)
                return 1
            if fill:
                print(f"resuming {len(fill)} session(s) in the panes iTerm2 restored...")
            if rex_fill:
                print(f"resuming {len(rex_fill)} session(s) in the panes Rex restored...")
            # each app's launch on its own: one that failed keeps no other
            # app's sessions from opening. What failed is said last - the
            # list's `o` shows the last line (_restore_failed)
            n, done, failed, rex_filled = 0, {}, [], 0
            try:
                for app, group, script, windows in launches:
                    if windows:
                        print(f"opening {windows} {app.label} {'tab' if app.by_tool else 'window'}(s)...")
                    sids = [e_.get("sessionId", "") for e_ in group]
                    sent.update(sids)
                    if app.by_tool:
                        its = rex_fill if app.key == terms.REX.key else {}
                        opened, wrong = launch_in_tabs(app, script, restore_deadline(len(script)), fill=its)
                        rex_filled += sum(1 for sid in opened if sid in its)
                        n += sum(1 for sid in opened if sid not in its)
                        failed += wrong
                        continue
                    filling = len(fill) if app.key == iterm.key else 0
                    r, why = launch(app, script, restore_deadline(windows + filling), sids)
                    if r is None:
                        failed.append(why)
                        continue
                    done[app.key] = r
                    n += windows
            except KeyboardInterrupt:
                _restore_failed(failed)     # before the stop: it says the launch may run
                raise
        finally:
            drop_claims([e_.get("sessionId", "") for e_ in openable
                         if e_.get("sessionId", "") not in sent])
        r = done.get(iterm.key)
        wrote = set((r.stdout or "").split()) if r is not None else set()
        filled = [e_ for e_ in in_iterm if fill.get(e_.get("sessionId", "")) in wrote]
        # iTerm2's misses: sessions the record restored says were in iTerm2 that
        # a launch which ran put in a new window, not in a pane iTerm2 restored.
        # One in no app ccwho knows was never in an iTerm2 pane, whatever an older
        # save says (that still picks its window: D6). `o` keeps this line on
        # screen (2026-09-30: every session missed its pane, and nothing said so)
        went = sum(1 for e_ in in_iterm if _record_key(e_) == iterm.key
                   and engine.restore_command(e_)
                   and not fill.get(e_.get("sessionId", ""))) if r is not None else 0
        # only a launch that ran says what it did not write: one that failed
        # may still write it (its claims hold), and a second window would fork
        missed = [e_ for e_ in in_iterm
                  if fill.get(e_.get("sessionId", "")) not in wrote | {None}] if r is not None else []
        if missed:
            # the script says it never wrote these: their panes closed in between
            for e_ in missed:
                print("its pane closed before ccwho could write to it - opening a new"
                      f" window: {_named(e_)}")
            again = engine.open_script(iterm, missed)
            try:
                r2, why = launch(iterm, again, restore_deadline(len(missed)),
                                 [e_.get("sessionId", "") for e_ in missed])
            except KeyboardInterrupt:
                _restore_failed(failed)
                raise
            if r2 is None:
                failed.append(why)
            else:
                n += len(missed)
                went += sum(1 for e_ in missed if _record_key(e_) == iterm.key)
        if filled:
            print(f"filled {len(filled)} pane(s) iTerm2 restored.")
        if rex_filled:
            print(f"filled {rex_filled} pane(s) Rex restored.")
        if went:
            print(f"{went} iTerm2 session(s) had no restored pane to go back into"
                  " - each is in a new window.")
        if n:
            print(f"opened {n} window(s). each is at its project, resuming its own session.")
        words = {}
        for app, group, *_ in launches:
            for e_ in group:
                word = engine.start_word(e_)
                words[word] = words.get(word, 0) + 1
        if on_hold or set(words) - {"claude"}:
            print("started: " + ", ".join(f"{k} with {w}" for w, k in sorted(words.items()))
                  + (f". Held: {len(on_hold)}, start {'it' if len(on_hold) == 1 else 'them'} yourself"
                     if on_hold else ""))
        _restore_failed(failed, opened=n + len(filled) + rex_filled)
        return 1 if failed else 0

    color = sys.stdout.isatty() and "NO_COLOR" not in os.environ and "--no-color" not in argv
    links = sys.stdout.isatty() and "--no-links" not in argv
    # one that still runs gets no resume line: `claude --resume` on it starts
    # a second process on one transcript. The links resolve at click time
    # (resolve_open); these lines are read now, so they say it now. The scan a
    # save takes: the ids are all it needs
    status, rows = {}, []
    try:
        rows, fleet = scan(cache={}, status=status, session_apps=False, samples=0)
        rows = rows + [r for r in engine.codex_rows(fleet) if r.get("tty")]
    except Exception:       # after a reboot this list is what you need: the scan only marks it
        status["source_ok"] = False
    # one seen running runs, whatever else could not be read (as `ccwho open`)
    live = {sid: r for r in rows for sid in engine.answers_for(r) if sid}
    sys.stdout.write(engine.render_restore(man, color=color, links=links, live=live,
                                            path=named))
    sys.stdout.write("\nadd --open to reopen these, each in the terminal app it was in.\n")
    if not status.get("source_ok", False):
        print("\nccwho restore: could not read which sessions run now - do not resume one"
              " that still runs: that starts a second process on it.")
    return 0


KEEP_USAGE = ("usage: ccwho keep <session> | --all   the account it runs on now is the right one:"
              " its `was ...` mark goes (--all: every mark)")


def keep(argv):
    """A session you moved to another account yourself: stop marking it."""
    if len(argv) != 1:
        print(KEEP_USAGE, file=sys.stderr)
        return 2
    status = {}
    rows, _ = scan(cache={}, status=status, session_apps=False, samples=0)
    if argv == ["--all"]:
        return _keep_all([r for r in rows if r.get("account_was")], not_read_whole(status))
    row, rc = _named_one("keep", argv[0], rows)
    if rc:
        return rc
    if row is None:
        hole = not_read_whole(status)
        print(f"ccwho keep: no running session is called {argv[0]!r}"
              + (f" - {hole}, so it may be running; rerun" if hole else " - see the names: ccwho ls"),
              file=sys.stderr)
        return 4 if hole else 1
    who = engine.brief.short_id(row.get("sessionId", ""))
    rec = row.get("start")
    unsure = engine.starts.why_held(rec) == "account" and engine.held_note(row)
    if not row.get("account_was") and not unsure:
        print(f"{who} runs on the account it should - nothing to keep")
        return 0
    why = engine.keep_account(row)
    if why:
        print(f"ccwho keep: {why}", file=sys.stderr)
        return 1
    _say_kept(row)
    return 0


def _say_kept(row):
    print(f"{engine.brief.short_id(row.get('sessionId', ''))} stays on"
          f" {row.get('account_now') or 'the account it runs on'}"
          + (f" (was {row['account_was']})" if row.get("account_was") else ""))
    if note := engine.held_note(row):
        print(f"a restore holds it: {note}")


def _keep_all(marked, hole):
    """Every session the list marks, each where it is. `hole`: the scan did not
    read them all, in words - then there may be more."""
    why = engine.keep_accounts(marked)
    for row in marked:
        if row.get("sessionId") not in why:
            _say_kept(row)
    for sid, said in why.items():
        print(f"ccwho keep: {engine.brief.short_id(sid)}: {said}", file=sys.stderr)
    if hole:
        print(f"ccwho keep: {hole}, so there may be more; rerun", file=sys.stderr)
    elif not marked:
        print("no session runs on another account than before - nothing to keep")
    return 1 if why else 4 if hole else 0


# What each command takes, in one place, so every command keeps the same rules
# (the owner's CLI revamp, 2026-10-06): --help or -h prints its usage, exit 0,
# and runs nothing; an unknown flag, a stray word, or a flag without its value
# exits 2 and runs nothing; --x=v is --x v; -y is --yes wherever --yes is.
# (flags, flags that take a value, words: None any, n exactly n; usage)
CLEAN_USAGE = "usage: ccwho clean [--mine] [--dry-run] [--yes] [--force]"
COMMAND_TAKES = {
    "ls": (LS_FLAGS, (), None, LS_USAGE),
    "show": (("--all", "--json", "--no-color"), (), None,
             "usage: ccwho show [<session>] [--all] [--json] [--no-color]   what that session was working on;"
             " no session: this one, from inside a session"),
    "open": ((), (), None, OPEN_USAGE),
    "restore": (("--open", "--check", "--list", "--windows", "--plain", "--no-color", "--no-links"),
                ("--from",), 0,
                "usage: ccwho restore [--open [--plain] | --check] [--from PATH] [--no-color] [--no-links]\n"
                "       ccwho restore --list\n"
                "       ccwho restore --windows"),
    "ps": (("--helpers", "--json", "--full"), ("--port",), 0, PS_USAGE),
    "kill": (("--pid",) + KILL_FLAGS, (), 1, KILL_USAGE),
    "clean": (("--mine",) + KILL_FLAGS, (), 0, CLEAN_USAGE),
    "stop": (STOP_FLAGS, (), 1, STOP_USAGE),
    "usage": (("--json",), (), None,
              "usage: ccwho usage [--json]          subscription usage, per account\n"
              "       ccwho usage name <id> <label>  a display name for an account"),
    "keep": (("--all",), (), 1, KEEP_USAGE),
    "purpose": ((), ("--session",), None, PURPOSE_USAGE),
    "now": ((), (), None, NOW_USAGE),
    # gone (D10): it takes what its usage names, and says where it went
    "directory": (("--json", "--named"), (), None, DIRECTORY_USAGE),
    "doctor": (("--json", "--no-color"), (), 0,
               "usage: ccwho doctor [--json] [--no-color]   is everything ccwho needs in place?"),
    "setup": (("--yes", "--no-hotkey", "--no-list", "--usage", "--no-usage", "--history", "--no-history"),
              ("--hotkey", "--proof"), 0,
              "usage: ccwho setup [--yes] [--hotkey KEY] [--no-hotkey] [--no-list] [--usage | --no-usage]\n"
              "       ccwho setup --history | --no-history\n"
              "       KEY: one of " + ", ".join(
                  f"{k} (the default)" if k == setup.DEFAULT_HOTKEY else k for k in setup.HOTKEYS)),
    # --out: where a test writes its manifest
    "save": ((), ("--out",), 0, "usage: ccwho save   record the live fleet (launchd runs it every 15 minutes)"),
    "statusline": ((), (), 0, "usage: ccwho statusline   Claude Code's statusLine command: its JSON on stdin"),
    "hotkey": ((), (), 0, "usage: ccwho hotkey   the live list, as the iTerm2 hotkey window starts it"),
    "url": ((), (), 1, "usage: ccwho url <ccwho://...>   what the clickable links call"),
}


def command_args(cmd, argv):
    """`argv` as `cmd` reads it - --x=v as --x v, -y as --yes - or the exit
    code when it is not to run: 0 after its usage (--help), 2 after why."""
    flags, values, count, usage_ = COMMAND_TAKES[cmd]

    def refuse(why):
        print(f"ccwho {cmd}: {why}", file=sys.stderr)
        print(usage_, file=sys.stderr)
        return 2
    if "--help" in argv or "-h" in argv:
        print(usage_)
        return 0
    out, words, i, given = [], [], 0, set()
    while i < len(argv):
        a = argv[i]
        if a == "-y" and "--yes" in flags:
            a = "--yes"
        name, eq, value = a.partition("=") if a.startswith("--") else (a, "", "")
        if name in values:
            if not eq:
                if i + 1 >= len(argv) or argv[i + 1].startswith("--"):
                    return refuse(f"{name} needs a value")
                i, value = i + 1, argv[i + 1]
            if not value:
                return refuse(f"{name} needs a value")          # --from= is no file
            if name in given:
                return refuse(f"{name} given twice")            # one value: no hidden winner
            given.add(name)
            out += [name, value]
        elif a.startswith("-"):
            if a not in flags:
                return refuse(f"unknown option {a}")
            out.append(a)
        else:
            words.append(a)
            out.append(a)
        i += 1
    if cmd == "usage" and words:
        if words[0] != "name":
            return refuse(f"unexpected word {words[0]!r}")
        if len(words) != 3 or len(out) != 3:
            return refuse("name takes an id and a label, and no option:"
                          " ccwho usage name <id> <label>")
    if count is not None and len(words) > count:
        return refuse(f"unexpected word {words[count]!r}")
    return out


def _arg(argv, flag, default):
    if flag in argv:
        i = argv.index(flag)
        if i + 1 < len(argv):
            return argv[i + 1]
    return default


def rex_windows_back(noted_only=False):
    """Rex.windows_back(); (0, "") when there is nothing to open, for `noted_only`."""
    rex = engine.terms.REX
    return rex.windows_back() if not noted_only or rex.windows_to_mind() else (0, "")


def restore_all(argv):
    """`ccwho restore`, and with --open Rex's windows after the sessions: Rex's server
    brings its tabs back, and its app opens one window. Only when some were noted, and
    Rex is open: of a session it had, restore() says to open Rex."""
    rc = restore(argv)
    if rc != 2 and any(arg == "--open" and before != "--from" for before, arg in zip(["", *argv], argv)):
        opened, why = rex_windows_back(noted_only=True)
        if opened:
            print(f"opened {opened} Rex window(s) again")
        if why:
            print(f"ccwho restore: {why}", file=sys.stderr)
            rc = rc or 1
    return rc


def _interruptible(command, args, name):
    """A command that may send a launch (open, restore): Ctrl-C ends it with
    exit 130 and a line, no traceback - one that came once a send began (in
    it, in what records it, or after it) says the launch may still run (a
    user who read only a traceback, or "nothing was sent", would take it as
    cancelled, and start the session by hand)."""
    _LOCAL.send_began = False
    try:
        return command(args)
    except KeyboardInterrupt:
        _LOCAL.interrupted = True               # _exit: dies of SIGINT
        if _LOCAL.__dict__.pop("send_began", False):
            print(f"ccwho {name}: stopped - {MAY_STILL_RUN}", file=sys.stderr)
        else:
            print(f"ccwho {name}: stopped - nothing was sent", file=sys.stderr)
        return 130


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    # Bare `ccwho` on a terminal is the live list. With options, or piped, it
    # is `ccwho ls` - the table scripts and agents read.
    if not argv and sys.stdout.isatty():
        return live_list()
    if argv and argv[0] in COMMAND_TAKES:
        args = command_args(argv[0], argv[1:])
        if isinstance(args, int):
            return args                     # its usage (--help), or why it does not run
        argv = [argv[0]] + args
    if argv and argv[0] == "kill":
        return kill_cli(argv[1:])
    if argv and argv[0] == "clean":
        return kill_cli(argv[1:], clean=True)
    if argv and argv[0] == "stop":
        return stop_cli(argv[1:])
    if argv and argv[0] == "save":
        rc = save(argv[1:])
        maybe_trim_log()          # after, so the save's own output is in what we bound
        return rc
    if argv and argv[0] == "restore":
        return _interruptible(restore_all, argv[1:], "restore")
    if argv and argv[0] == "ls":
        return ls(argv[1:])
    if argv and argv[0] == "ps":
        return ps(argv[1:])
    if argv and argv[0] == "purpose":
        return purpose_cli(argv[1:])
    if argv and argv[0] == "now":
        return now_cli(argv[1:])
    if argv and argv[0] == "directory":
        return directory_cli(argv[1:])
    if argv and argv[0] == "statusline":
        return statusline(argv[1:])
    if argv and argv[0] == "usage":
        return accounts(argv[1:])
    if argv and argv[0] == "doctor":
        return doctor(argv[1:])
    if argv and argv[0] == "setup":
        return setup_cmd(argv[1:])
    if argv and argv[0] == "hotkey":
        return hotkey_window(argv[1:])
    if argv and argv[0] == "show":
        return show(argv[1:])
    if argv and argv[0] == "open":
        return _interruptible(lambda args: open_session(args, from_index=True), argv[1:], "open")
    if argv and argv[0] == "keep":
        return keep(argv[1:])
    if argv and argv[0] == "url":
        return url(argv[1:])
    if argv and not argv[0].startswith("-"):
        # a word is no search: a mistyped or removed command must not run as one
        print(f"ccwho: unknown command {argv[0]!r} - `ccwho --help` lists them",
              file=sys.stderr)
        return 2
    if "--help" in argv or "-h" in argv:
        print(__doc__.strip())
        print("\nusage: ccwho                                      the live list (on a terminal)")
        print("       ccwho save                                 record the live fleet (BEFORE a reboot)")
        print("       ccwho restore [--open] [--from PATH] [--no-color] [--no-links]  list it back / reopen them")
        print("       ccwho restore --open --plain               ... and what is held too, with plain claude")
        print("       ccwho restore --check                      would it restore? (run BEFORE you reboot)")
        print("       ccwho restore --list                       every saved manifest, and what it holds")
        print("       ccwho restore --windows                    open Rex's windows again (after a restart)")
        print("       ccwho ls [words] [--all] [--needs-you] [--json] [--named] [--no-color] [--no-links]  the table, or every session matching;")
        print("                                                  `ccwho` with options, or piped, is this")
        print("                                                  (--all: sessions a program started too;")
        print("                                                  --needs-you: the sessions the list puts on top;")
        print("                                                  Claude Code sessions only, no Codex thread;")
        print("                                                  --named: who is there to ask, and what each is for)")
        print("       ccwho show [<session>] [--all] [--json] [--no-color]  what that session was working on;")
        print("                                                  no session: this one, from inside a session")
        print("       ccwho ps [--port N] [--helpers] [--json] [--full]  what agents started, and their ports")
        print("       ccwho kill <pid>|:<port>|<session> [--pid] [--dry-run] [--yes] [--force]  kill a tree, a port's holder or what a session started - lists, then asks")
        print("       ccwho stop <session> [--and-procs] [--dry-run] [--yes]  stop a background session (its conversation is kept) - asks")
        print("       ccwho clean [--mine] [--dry-run] [--yes] [--force]      kill what ended sessions left - lists, then asks")
        print("       ccwho usage [--json]                       subscription usage, per account")
        print("       ccwho usage name <id> <label>              a display name for an account")
        print("       ccwho directory                            gone: ccwho ls --named (text), ccwho ls --json")
        print("       ccwho purpose [--session NAME] [TEXT]      what a named session is for")
        print("       ccwho now [TEXT]                           from inside a session: what it works on")
        print("       ccwho statusline                           Claude Code's statusLine command (records usage)")
        print("       ccwho doctor [--json] [--no-color]         is everything ccwho needs in place?")
        print("       ccwho setup [--yes] [--hotkey KEY] [--no-hotkey] [--no-list]  install what ccwho needs, once")
        print("       ccwho setup --no-usage | --usage           turn usage info off / back on")
        print("       ccwho setup --no-history | --history       do not read the shell history / read it again")
        print("       ccwho keep <session> | --all               the account it runs on now is the right one")
        print("       ccwho open <session>                       go to it: its window (iTerm2, Terminal.app),")
        print("                                                  a window for a background one, or reopen")
        print("                                                  an ended one. <session>: its id, name, tty,")
        print("                                                  pid, or words of its title")
        print("       ccwho url  <ccwho://...>                   what the clickable links call")
        print("\nEvery command: --help (or -h) prints its usage and runs nothing; an")
        print("unknown option or word is refused (exit 2), and so is an option given two")
        print("values; --flag=value is --flag value; -y is --yes. restore takes one mode at")
        print("a time. ls, show, restore and doctor: --no-color, NO_COLOR or no terminal: no colour.")
        print("Exit codes: 0 done; 1 not done or not found; 2 a usage error or several matches;")
        print("3 needs --yes; 4 could not tell (a source could not be read); 130 interrupted.")
        print("\nusage: 5h 42%↓/60% = 42% of the 5-hour budget used, 60% of the 5 hours gone;")
        print("       ↓ on pace, ↑ faster than time passes; ↻ when it resets")
        print("\nThe tty column is a clickable link when stdout is a terminal, and so is")
        print("each project name in `ccwho restore` - that one reopens the session if")
        print("its window is gone, and focuses it if it is still up.")
        print("`ccwho setup` registers the ccwho:// scheme. ls and restore: --no-links prints no links.")
        return 0
    args = command_args("ls", argv)          # `ccwho` with options, or piped, is `ccwho ls`
    return args if isinstance(args, int) else ls(args)


def _exit(rc):
    """The process's end: one whose command was stopped by Ctrl-C
    (_interruptible) dies of SIGINT, as an uncaught one does - bash ends a
    loop around it only when its child died of SIGINT - once what it printed
    is flushed (a file or a pipe holds it in a buffer); else rc."""
    if _LOCAL.__dict__.pop("interrupted", False):
        for out in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                out.flush()
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGINT)
    raise SystemExit(rc)


if __name__ == "__main__":
    _exit(main())
