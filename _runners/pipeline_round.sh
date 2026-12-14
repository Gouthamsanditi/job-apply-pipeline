#!/bin/bash
# One unattended pipeline round: collect (all sources) WHILE applying to what is already queued, then apply to
# what the collection added. Logs: logs/collect_<stamp>.log, logs/apply_<stamp>_1.log, logs/apply_<stamp>_2.log
# (+ logs/apply_<stamp>_wN_1.log / _wN_2.log for the other workers).
# each apply step runs SEVERAL workers at once, one per group of job sites
# (APPLY_GROUPS, '|'-separated), each with its own Chrome (ports 9333, 9341 ... 9351 — never 9222/9335/9337).
# Every worker keeps its own per-site spacing; the shared record files are locked (statelock.py).
# STOP (never mid-submit): touch logs/STOP_APPLY — every worker ends its batch before its next application; then
#   pkill -f pipeline_round.sh; pkill -f ashby_lane.sh; pkill -f collect_more.py. Remove logs/STOP_APPLY before the
#   next round.
# the Ashby worker runs in its own lane (_runners/ashby_lane.sh) and is NOT waited for — see that file.
# JOB_PIPELINE_STEP names the two apply steps in the dashboard's Activity record. Runs from wherever the folder lives; Python = $JOB_PIPELINE_PY, else the folder's .venv, else python3.
cd "$(dirname "$0")/.." || exit 1
PY="${JOB_PIPELINE_PY:-}"
[ -z "$PY" ] && [ -x .venv/bin/python ] && PY=.venv/bin/python
[ -z "$PY" ] && PY=python3
LIMIT="${APPLY_LIMIT:-150}"
# Greenhouse held a third of the queue (112 of 341) and set the night's pace alone; two workers share it,
# split by company (site@i/n -> gh_filler.py --shard i/n). Six workers, six Chromes.
# Ashby too (61 of 294 queued; no spam / rate-limit replies seen on any site): seven workers.
# 691 new company boards (Common Crawl) -> 112 Greenhouse / 89 Ashby / 27 Lever companies queued:
# Greenhouse in three, Lever joins the small sites (still seven Chromes: the Mac had 6.8 of 8 GB swap in use).
# -03:31: with TWO Ashby workers, Ashby's reCAPTCHA appeared at Submit on 4 of 6 sends (about 1 in 30
# with one worker before): back to one Ashby worker. Its Chrome goes to a fourth Greenhouse worker: Greenhouse holds the
# most companies (95 of ~230 queued) and showed no CAPTCHA or spam reply in 84 sends at its 20-32 s spacing.
# the queue was Greenhouse 136 (75 companies), Ashby 117, small sites 82 (Lever 31, SmartRecruiters 29,
# Breezy 17 now readable again), Workable 57. Four Greenhouse workers finished in ~1.4 h while ONE worker had all 82
# small-site jobs (~3.4 h). Lever gets its own worker; Greenhouse goes back to three (~1.9 h each). Still seven Chromes.
# the SmartRecruiters board finder added 146 companies; one collection kept 183 new SmartRecruiters
# jobs (~50 companies, one application per company per pass). SmartRecruiters gets a worker of its own (still ONE:
# its DataDome wall blocked 34 postings in a row at 01:45); the small sites join Workable, which finishes early.
GROUPS_SPEC="${APPLY_GROUPS:-workable,workable_view,recruitee,breezy,jobvite,ripplehire,dayforce|greenhouse@0/3|greenhouse@1/3|greenhouse@2/3|lever|smartrecruiters|ashby}"
PORTS=(9333 9341 9343 9345 9347 9349 9351)
mkdir -p logs
S="${ROUND_STAMP:-$(date +%Y-%m-%d_%H%M)}"   # the dashboard passes its run id, so it can find these logs
# logs/STOP_ROUND is the rounds loop's cut of the PREVIOUS round's tail; a new round starts clean. Every
# worker of this round splits its site's companies with the same per-round salt (gh_filler --shard).
rm -f logs/STOP_ROUND
export JOB_PIPELINE_SHARD_SALT="$S"

run_worker() {   # $1 = worker index, $2 = job-site group. Pass 1 (queued) now; pass 2 (new) once the collection ends.
  # each worker starts its second pass as soon as ITS first pass and the collection are done, instead of
  # waiting for the slowest worker (the 4-company worker sat idle for 100 minutes while Workable worked through 30).
  local i="$1" grp="$2" port="${PORTS[$1]}" pre shard=()
  if [ "$i" -eq 0 ]; then pre="logs/apply_${S}"; else pre="logs/apply_${S}_w$((i+1))"; fi
  if [[ "$grp" == *@* ]]; then shard=(--shard "${grp#*@}"); grp="${grp%@*}"; fi
  [ -e logs/STOP_APPLY ] || JOB_PIPELINE_CDP_PORT="$port" JOB_PIPELINE_STEP=queued "$PY" -u gh_filler.py --submit --limit "$LIMIT" --ats "$grp" "${shard[@]}" > "${pre}_1.log" 2>&1
  while kill -0 "$COLLECT" 2>/dev/null; do sleep 15; done
  [ -e logs/STOP_APPLY ] || [ -e logs/STOP_ROUND ] || JOB_PIPELINE_CDP_PORT="$port" JOB_PIPELINE_STEP=new "$PY" -u gh_filler.py --submit --limit "$LIMIT" --ats "$grp" "${shard[@]}" > "${pre}_2.log" 2>&1
}

"$PY" -u _runners/collect_more.py > "logs/collect_$S.log" 2>&1 &
COLLECT=$!
IFS='|' read -ra GRPS <<< "$GROUPS_SPEC"
WPIDS=()
ashby_running() {   # an Ashby worker of THIS folder: a lane from an earlier round, or its worker left running
  local p
  for p in $(pgrep -f "ashby_lane[.]sh|gh_filler[.]py --submit .*--ats ashby( |$)"); do
    [ "$(lsof -a -p "$p" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p')" = "$PWD" ] && return 0
  done
  return 1
}
for i in "${!GRPS[@]}"; do
  [ -e logs/STOP_APPLY ] && break
  if [ "${GRPS[$i]}" = "ashby" ]; then
    # one Ashby worker at a time, ever (two drew its reCAPTCHA); it may outlive this round (ashby_lane.sh)
    if ashby_running; then
      echo "ashby: a worker from an earlier round is still running: not starting another"
    else
      if [ "$i" -eq 0 ]; then pre="logs/apply_${S}"; else pre="logs/apply_${S}_w$((i+1))"; fi
      nohup caffeinate -i /bin/bash _runners/ashby_lane.sh "$pre" "${PORTS[$i]}" "$COLLECT" "$LIMIT" > /dev/null 2>&1 &
      echo "ashby: started in its own lane (pid $!); the round does not wait for it"
    fi
    sleep 20
    continue
  fi
  run_worker "$i" "${GRPS[$i]}" &
  WPIDS+=($!)
  sleep 20     # staggered: the workers' start-up checks (mailbox, pool) do not all run at once
done
wait "$COLLECT"
[ "${#WPIDS[@]}" -gt 0 ] && wait "${WPIDS[@]}"
echo "round $S done" >> logs/rounds.log
