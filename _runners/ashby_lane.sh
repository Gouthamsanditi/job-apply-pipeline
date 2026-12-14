#!/bin/bash
# The Ashby worker of a round, run on its own ("Ashby lane"), started by pipeline_round.sh.
# Why : Ashby is the one site that rests for hours (its reCAPTCHA at Submit -> logs/bot_walls.json) and has
# ONE worker (two drew the reCAPTCHA). Inside the round it held every round open: round 3 waited ~4 h on 106 Ashby jobs
# while the six other Chromes sat idle and nothing new was collected. As its own process it may outlive its round; the
# next round sees it running and does not start a second Ashby worker (one Ashby worker at a time, always).
# Its command line deliberately does not look like a round (start_round.running ignores Ashby workers).
# Args: $1 = log prefix (logs/apply_<stamp>_w7), $2 = Chrome port, $3 = the round's collection pid, $4 = limit.
# STOP: touch logs/STOP_APPLY (the worker ends before its next application), then pkill -f ashby_lane.sh.
cd "$(dirname "$0")/.." || exit 1
PY="${JOB_PIPELINE_PY:-}"
[ -z "$PY" ] && [ -x .venv/bin/python ] && PY=.venv/bin/python
[ -z "$PY" ] && PY=python3
pre="$1"; port="$2"; collect="$3"; limit="${4:-150}"
export JOB_PIPELINE_LANE=ashby    # its workers ignore logs/STOP_ROUND (the loop's round-tail cut); STOP_APPLY stops them
[ -e logs/STOP_APPLY ] || JOB_PIPELINE_CDP_PORT="$port" JOB_PIPELINE_STEP=queued "$PY" -u gh_filler.py --submit --limit "$limit" --ats ashby > "${pre}_1.log" 2>&1
while [ -n "$collect" ] && kill -0 "$collect" 2>/dev/null; do sleep 15; done
[ -e logs/STOP_APPLY ] || JOB_PIPELINE_CDP_PORT="$port" JOB_PIPELINE_STEP=new "$PY" -u gh_filler.py --submit --limit "$limit" --ats ashby > "${pre}_2.log" 2>&1
