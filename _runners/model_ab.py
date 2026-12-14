#!/usr/bin/env python3
"""FILL-ONLY model A/B. Runs the real apply agent against real Ashby postings but never submits,
so a weak model cannot burn a company (one application per employer is all you get).

All state (audit, uncertain answers, not-applied queue) is written to a throwaway directory so a
test run cannot pollute the real queues or blacklist good companies.

  MODEL=gpt-6-luna LIMIT=5 OUTDIR=/tmp/ab python _runners/model_ab.py
"""
import os, sys, re, json, shutil, asyncio, types
os.environ["BROWSER_USE_CALCULATE_COST"] = "true"
GO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # the repo folder
sys.path.insert(0, GO); os.chdir(GO)
import apply_with_browser_use as a

MODEL = os.environ.get("MODEL", "gpt-6-luna")
LIMIT = int(os.environ.get("LIMIT", "5"))
OUTDIR = os.environ.get("OUTDIR") or os.path.join("/tmp", f"ab-{MODEL}")
os.makedirs(OUTDIR, exist_ok=True)
# Seed with the REAL applied history so company-dedup picks the same fresh companies a live run
# would face — without that the test would target companies already applied to.
for f in ("applied_companies.json", "applied_jobs.json"):
    shutil.copy(os.path.join(GO, f), os.path.join(OUTDIR, f))

cfg = a.load_config()
cfg["browserCdpUrl"] = "http://localhost:9333"
cfg["browserUseModel"] = MODEL
cfg["outputFileDirectory"] = OUTDIR
cfg["fallbackModel"] = None      # measure the model UNAIDED — a fallback would mask its failures
cfg["interJobDelaySeconds"] = 10  # nothing is submitted, so anti-spam pacing is unnecessary
cfg = a.validate_candidate(cfg)

CORE = re.compile(r"machine learning|ml engineer|ai engineer|applied|data scien|deep learning|nlp|llm|software engineer|backend|full ?stack|generative|agentic|platform|developer|infrastructure", re.I)
remote = lambda j: "remote" in (j.get("location") or "").lower()
store = json.load(open("external_jobs.json"))
cand = [j for j in store if a.detect_ats(j.get("external_apply_url", "")) == "ashby"
        and remote(j) and CORE.search(j.get("title", "") or "")]

# Same board-API live-check as the real runner: only apply to postings that are actually open.
import requests, functools, concurrent.futures
@functools.lru_cache(maxsize=512)
def live_ids(org):
    try:
        r = requests.get(f"https://api.ashbyhq.com/posting-api/job-board/{org}", timeout=15,
                         headers={"User-Agent": "Mozilla/5.0"})
        return frozenset(str(x.get("id")) for x in r.json().get("jobs", [])) if r.status_code == 200 else None
    except Exception:
        return None
orgs = {m.group(1) for j in cand if (m := re.search(r"ashbyhq\.com/([^/]+)/", j["external_apply_url"]))}
with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
    list(ex.map(live_ids, orgs))
def live(j):
    m = re.search(r"ashbyhq\.com/([^/]+)/([0-9a-fA-F-]{8,})", j["external_apply_url"])
    if not m: return True
    ids = live_ids(m.group(1))
    return True if ids is None else m.group(2) in ids
before = len(cand); cand = [j for j in cand if live(j)]
cand.sort(key=lambda j: j.get("company", ""))
print(f"[ab] model={MODEL} FILL-ONLY limit={LIMIT} | live {before}->{len(cand)} | state -> {OUTDIR}")

args = types.SimpleNamespace(submit=False, limit=LIMIT, max_steps=75, jobs_file=None)
asyncio.run(a.apply_all(cand, cfg, args))
