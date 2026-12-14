#!/usr/bin/env python3
"""Start ONE pipeline round (pipeline_round.sh) detached under caffeinate — unless one is already running.

Used by the twice-daily scheduled task (the candidate's call collect + apply sooner after roles are posted).
Prints what it did. A round survives the calling session (start_new_session); to STOP it see pipeline_round.sh.
"""
import os
import re
import json
import time
import subprocess
import sys
from datetime import datetime

GO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # the pipeline folder, wherever it lives
os.chdir(GO)


def _cwd(pid):
    out = subprocess.run(["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"], capture_output=True, text=True).stdout
    return next((l[1:] for l in out.splitlines() if l.startswith("n")), "")


def _ashby_worker(pid):
    """the Ashby worker runs in its own lane (_runners/ashby_lane.sh) and may outlive its round (Ashby
    rests for hours); it is not a round, and must not keep the next one from starting."""
    cmd = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
    return bool(re.search(r"--ats ashby(\s|$)", cmd))


def running():
    """Round processes started from THIS folder (another copy of the pipeline on the same Mac is not ours)."""
    out = subprocess.run(["pgrep", "-f", r"pipeline_round\.sh|gh_filler\.py --submit|collect_more\.py"],
                         capture_output=True, text=True).stdout.split()
    return [p for p in out if p != str(os.getpid()) and os.path.realpath(_cwd(p)) == os.path.realpath(GO)
            and not _ashby_worker(p)]


if __name__ == "__main__":
    busy = running()
    if busy:
        print(f"a round is already running (pids {', '.join(busy)}) — not starting another")
        sys.exit(0)
    # the round keeps the same step-by-step record a dashboard run does (events.py), and is listed in the dashboard's
    # Activity next to the runs it started itself (dashboard_runs.json; Stop safely works on it too)
    os.makedirs("logs", exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    log, events = os.path.join("logs", f"round_{stamp}.log"), os.path.join("logs", f"events_{stamp}.jsonl")
    env = dict(os.environ, JOB_PIPELINE_PY=sys.executable, ROUND_STAMP=stamp, JOB_PIPELINE_EVENTS=os.path.join(GO, events))
    p = subprocess.Popen(["caffeinate", "-i", "/bin/bash", "_runners/pipeline_round.sh"], env=env,
                         stdout=open(log, "w"), stderr=subprocess.STDOUT, start_new_session=True)
    try:
        runs = json.load(open("dashboard_runs.json", encoding="utf-8"))
    except (OSError, ValueError):
        runs = {}
    runs[stamp] = {"kind": "round", "label": "Full round (scheduled)", "pid": p.pid, "log": log, "events": events,
                   "state": "running", "started": datetime.now().strftime("%Y-%m-%d %H:%M"), "t0": time.time(),
                   "limit": int(os.environ.get("APPLY_LIMIT") or 150)}
    with open("dashboard_runs.json.tmp", "w", encoding="utf-8") as f:
        json.dump(runs, f, indent=1)
    os.replace("dashboard_runs.json.tmp", "dashboard_runs.json")
    print(f"round started (pid {p.pid}); logs in {GO}/logs, 'round … done' is appended to logs/rounds.log")
