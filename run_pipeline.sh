#!/usr/bin/env bash
# Auto-collect external jobs, then auto-apply to the top matches.
#
# Usage:
#   ./run_pipeline.sh              # collect, then FILL-ONLY apply to 10 (review; nothing submitted)
#   ./run_pipeline.sh 25           # collect, then FILL-ONLY apply to 25
#   ./run_pipeline.sh 25 submit    # collect, then SUBMIT real applications to 25
#
# Notes:
#   - Collection is logged-out (no LinkedIn login; won't touch your recommendations).
#   - Default is FILL-ONLY so you can review forms before anything is submitted.
#   - Requires: pip install -r requirements.txt  (+ browser-use & chromium for applying).
set -euo pipefail

LIMIT="${1:-10}"
MODE="${2:-fill}"

echo "==> [1/2] Collecting jobs (logged-out) -> external_jobs.json"
python collect_external_jobs.py

echo "==> [2/2] Applying (limit=$LIMIT, mode=$MODE)"
if [ "$MODE" = "submit" ]; then
  python apply_with_browser_use.py --limit "$LIMIT" --submit
else
  python apply_with_browser_use.py --limit "$LIMIT"
fi

echo "==> Done. Collected -> external_jobs.json | applied (submitted) -> applied_jobs.json"
