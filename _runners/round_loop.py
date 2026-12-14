#!/usr/bin/env python3
"""Run pipeline rounds back to back until stopped (the candidate's call "keep applying", no schedules).

Each round is started by _runners/start_round.py (detached, registered in the dashboard's Activity). This loop waits
for it to finish, starts the answer review alongside, rests GAP minutes (env ROUND_GAP_MIN, default 30), then starts
the next one.

To STOP: kill this loop first (its pid is in logs/round_loop.pid), then touch logs/STOP_APPLY (every worker, the Ashby
lane too, ends before its next application) and kill pipeline_round.sh / ashby_lane.sh / collect_more.py. The
dashboard's "Stop safely" does all of this.
"""
import json
import os
import sys
import time
import subprocess
from datetime import datetime

GO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(GO)
sys.path.insert(0, os.path.join(GO, "_runners"))
import start_round  # noqa: E402  (its running knows which round processes belong to this folder)

GAP = int(os.environ.get("ROUND_GAP_MIN", "30"))
# the round's slow tail. Once the collection is over and only 1-3 apply workers are still busy (the other
# Chromes idle), the loop ends the round: logs/STOP_ROUND makes those workers stop before their next application, the
# next round starts with every Chrome and a fresh collection, and the unfinished postings stay queued (spread over
# that round's workers: the shard split is salted per round). The Ashby lane ignores STOP_ROUND. Off: ROUND_TAIL_MIN=0
TAIL_MIN = int(os.environ.get("ROUND_TAIL_MIN", "20"))
TAIL_WORKERS = 3
ROUND_STOP = os.path.join(GO, "logs", "STOP_ROUND")
# the candidate's choice ROUND_MAX=N ends the loop after N rounds: every worker (the Ashby
# lane too) is stopped, the answer review reads everything that was sent, and the loop exits. 0 / unset = no limit.
ROUND_MAX = int(os.environ.get("ROUND_MAX", "0") or 0)


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M} {msg}", flush=True)


def main():
    os.makedirs("logs", exist_ok=True)
    with open("logs/round_loop.pid", "w") as f:
        f.write(str(os.getpid()))
    n = 0
    while True:
        try:
            n = one_round(n)
        except OSError as e:
            # a Chrome hit the per-user process limit, fork failed in start_round.running and this
            # loop died: no round started after the one then running. A failed fork now costs a minute, not the loop.
            log(f"loop error, retrying in 1 min: {type(e).__name__}: {e}")
            time.sleep(60)


def one_round(n):
    if start_round.running():
        log("a round is already running: waiting for it")
    else:
        n += 1
        log(f"starting round {n}")
        subprocess.run([sys.executable, "_runners/start_round.py"], check=False)
        time.sleep(60)
    started = time.time()
    while start_round.running():
        tail_cut(started)
        time.sleep(60)
    if os.path.exists(ROUND_STOP):
        try:
            os.remove(ROUND_STOP)
        except OSError:
            pass
    log(f"round {n} finished")
    last = bool(ROUND_MAX) and n >= ROUND_MAX
    if last:
        with open(APPLY_STOP, "w") as f:
            f.write(f"round_loop: round limit ({ROUND_MAX}) reached at {datetime.now():%Y-%m-%d %H:%M}\n")
        log(f"round limit ({ROUND_MAX}) reached: STOP_APPLY set; waiting for the Ashby lane to end its current application")
        _wait_ashby(25 * 60)
    if not review():
        log("STOPPED by the answer review: nothing more is applied until the problem is fixed and the loop is restarted")
        sys.exit(0)
    if last:
        log("STOPPED after the round limit; the answer review has read everything sent. Restart the loop to go on.")
        sys.exit(0)
    inbox()
    log(f"the next round starts in {GAP} min")
    time.sleep(GAP * 60)
    return n


def inbox():
    """Replies from employers (a shortlist, a time-limited assignment, an interview invite) must not sit unseen
    while rounds keep running. After every round inbox_watch.py (READ-ONLY: nothing is marked read, moved or sent) reads the new mail;
    each new item that needs the candidate (interview, assessment, recruiter, a person's reply, offer) is logged here as
    "INBOX ..." and shown as a Mac notification. Links are never logged (some carry login tokens). Never stops the loop."""
    path = os.path.join(GO, "inbox_actions.json")

    def _load():
        try:
            return json.load(open(path, encoding="utf-8"))
        except (OSError, ValueError):
            return {}
    before = set(_load())
    try:
        r = subprocess.run([sys.executable, "-u", "inbox_watch.py"], stdout=open("logs/inbox_watch_last.log", "w"),
                           stderr=subprocess.STDOUT, timeout=15 * 60, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        log(f"inbox check failed: {type(e).__name__}: {e}")
        return
    if r.returncode:
        log(f"inbox check exited with code {r.returncode} (see logs/inbox_watch_last.log)")
        return
    new = sorted((v for k, v in _load().items() if k not in before and not v.get("done")),
                 key=lambda v: v.get("date") or "")
    if not new:
        return
    log(f"INBOX: {len(new)} new item(s) need you (the dashboard's inbox list; inbox_digests/{datetime.now():%Y-%m-%d}.md)")
    for v in new:
        dl = f" (deadline: {v['deadline']})" if v.get("deadline") else ""
        log(f"  INBOX {v.get('kind')}: {v.get('company') or v.get('sender') or '?'}: {(v.get('action') or '')[:140]}{dl}")
    msg = "; ".join(f"{v.get('company') or '?'}: {v.get('kind')}" for v in new)[:220]
    try:
        subprocess.run(["osascript", "-e", f"display notification {json.dumps(msg, ensure_ascii=False)} "
                        f"with title \"Job replies: {len(new)} need you\""], timeout=20, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass


# a 23-min collection ended at 23:29, the "new jobs" workers started, and the cut fired at 23:30 —
# the 4 office roles judged APPLY in that collection were never tried. The new-jobs pass gets this long first.
TAIL_AFTER_COLLECT_MIN = int(os.environ.get("ROUND_TAIL_AFTER_COLLECT_MIN", "10"))
_last_collect = {"t": 0.0}


def tail_cut(started):
    if not TAIL_MIN or os.path.exists(ROUND_STOP) or time.time() - started < TAIL_MIN * 60:
        return
    cmds = [subprocess.run(["ps", "-o", "command=", "-p", p], capture_output=True, text=True).stdout
            for p in start_round.running()]
    if any("collect_more.py" in c for c in cmds):
        _last_collect["t"] = time.time()
        return                                   # workers between their two passes look idle: not a tail yet
    if time.time() - _last_collect["t"] < TAIL_AFTER_COLLECT_MIN * 60:
        return                                   # the new-jobs pass has only just started
    workers = [c for c in cmds if "gh_filler.py --submit" in c]
    if 1 <= len(workers) <= TAIL_WORKERS:
        with open(ROUND_STOP, "w") as f:
            f.write(f"round_loop: tail cut at {datetime.now():%H:%M}\n")
        log(f"tail cut: {len(workers)} worker(s) left after {int((time.time() - started) // 60)} min "
            f"({' | '.join(c.split('--ats')[-1].strip()[:40] for c in workers)}): they stop after their current application")


REVIEW_STOP = os.path.join(GO, "logs", "REVIEW_STOP.txt")
APPLY_STOP = os.path.join(GO, "logs", "STOP_APPLY")


def _wait_ashby(limit_s):
    """Wait (at most limit_s) until the Ashby lane of this folder has ended, so the review sees all it sent."""
    end = time.time() + limit_s
    while time.time() < end:
        pids = subprocess.run(["pgrep", "-f", r"ashby_lane\.sh"], capture_output=True, text=True).stdout.split()
        if not [p for p in pids if os.path.realpath(start_round._cwd(p)) == os.path.realpath(GO)]:
            log("the Ashby lane has ended")
            return
        time.sleep(30)
    log("the Ashby lane is still running after the wait (STOP_APPLY is set: it sends nothing more)")


def _reviews():
    try:
        return json.load(open(os.path.join(GO, "answer_reviews.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _stop_all(why, lines):
    """Stop every worker before its next application (the Ashby lane too) and say why."""
    with open(APPLY_STOP, "w") as f:
        f.write(f"round_loop answer review {datetime.now():%Y-%m-%d %H:%M}: {why}\n")
    with open(REVIEW_STOP, "w") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M} {why}\n" + "".join(f"  {x}\n" for x in lines))


def review():
    """The candidate's request : a monitor on the answers the bot sends. answer_review.py reviews every newly sent
    application (wrong, made-up or robotic answers) and rewrites notes/answer_review.md.
    the review runs BEFORE the
    next round (it used to run alongside it, so a wrong answer could keep going out for another round), and a SERIOUS
    problem in any newly sent application stops everything (logs/STOP_APPLY; the details in logs/REVIEW_STOP.txt) until
    it is fixed. A review that cannot run stops too: no answers go out unchecked. Returns True to go on."""
    before = set(_reviews())
    try:
        r = subprocess.run([sys.executable, "-u", "answer_review.py"], stdout=open("logs/answer_review_last.log", "w"),
                           stderr=subprocess.STDOUT, timeout=45 * 60, check=False)
    except Exception as e:                      # noqa: BLE001
        _stop_all(f"the answer review did not run ({type(e).__name__}: {e})", [])
        log(f"answer review failed: {type(e).__name__}: {e}")
        return False
    after = _reviews()
    new = [(u, v) for u, v in after.items() if u not in before]
    serious = [(u, v) for u, v in new if v.get("verdict") == "serious_issues"]
    log(f"answer review: {len(new)} newly sent application(s) reviewed, {len(serious)} with serious issues"
        + ("" if r.returncode == 0 else f" (exit code {r.returncode})"))
    if r.returncode != 0:
        _stop_all(f"the answer review exited with code {r.returncode} (see logs/answer_review_last.log)", [])
        return False
    if serious:
        lines = []
        for u, v in serious:
            for f_ in v.get("findings") or []:
                if f_.get("severity") == "serious":
                    lines.append(f"{v.get('company')} | {v.get('title')} | {f_.get('kind')} | {str(f_.get('question'))[:90]} "
                                 f"| {str(f_.get('problem'))[:160]} | {u}")
        _stop_all(f"{len(serious)} newly sent application(s) with serious answer problems", lines)
        for x in lines:
            log(f"  serious: {x[:200]}")
        return False
    return True


if __name__ == "__main__":
    main()
