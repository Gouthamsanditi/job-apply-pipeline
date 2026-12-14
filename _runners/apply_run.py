#!/usr/bin/env python3
"""No-gate apply run, Sonnet 5 + locked config. Prioritizes by ATS land-rate
(Lever/SmartRecruiters ~93% first, Ashby after) + pacing + spam-retry. LIMIT env sets batch size."""
import os, sys, re, json, asyncio, types
os.environ["BROWSER_USE_CALCULATE_COST"] = "true"
GO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # the repo folder
sys.path.insert(0, GO); os.chdir(GO)
import apply_with_browser_use as a

cfg = a.load_config()
cfg["browserCdpUrl"] = "http://localhost:9333"   # DEDICATED port — 9222 is the LinkedIn bot's Chrome
cfg["browserUseModel"] = "claude-sonnet-5"
cfg = a.validate_candidate(cfg)
print(f"[knobs] vision={cfg.get('visionDetailLevel')} hist={cfg.get('maxHistoryItems')} "
      f"pacing={cfg.get('interJobDelaySeconds')}s")

# ATS filter (default Ashby+Lever; ATS env override, e.g. ATS=greenhouse for the gate-rate test).
# SmartRecruiters/Recruitee excluded by default — upload widgets our CDP action can't reach.
NOGATE = set(os.environ.get("ATS", "ashby,lever").split(","))
CORE = re.compile(r"machine learning|ml engineer|ai engineer|applied|data scien|deep learning|nlp|llm|software engineer|backend|full ?stack|generative|agentic|platform|developer|infrastructure", re.I)
ML = re.compile(r"machine learning|ml engineer|ai engineer|applied|data scien|deep learning|nlp|llm|generative|agentic", re.I)
remote = lambda j: "remote" in (j.get("location") or "").lower()
# CORE matches on "developer"/"platform"/"applied", which also catches Developer Relations,
# Developer Advocate and community/support roles — non-IC positions outside the target profile.
# Measured: 14 such postings in the pool, ~$11/pass plus applications the candidate would not want sent.
# NOTE: "developer experience" is deliberately NOT excluded — DevEx/platform is an internal IC
# engineering discipline, not advocacy. Excluding it dropped real Software Engineer roles.
NON_IC = re.compile(r"developer relations|dev ?rel\b|developer advocate|"
                    r"evangelis|community manager|community support|technical writer|"
                    r"advocate, |, advocate", re.I)
SKIP_CO = set()                    # company slugs to leave out of this run
ATS_RANK = {"lever": 0, "ashby": 1}

# Don't re-pay to fail again: URLs a past run proved are gone, or hard-blocked by a captcha /
# anti-spam wall. NOTE the agent's wording varies — "no longer AVAILABLE" is the phrase it writes
# most often for a closed posting, and the original list only matched "no longer exists", so those
# postings were silently retried run after run.
_SKIP_REASONS = (
    # posting is gone
    "404", "410", "no longer exists", "no longer available", "no longer accepting",
    "no longer open", "couldn't find", "couldn\u2019t find", "could not find",
    "posting has closed", "posting is closed", "position has been filled",
    "job is closed", "page not found",
    # hard-blocked (a wall we cannot pass, not worth another $0.8)
    "hcaptcha", "captcha", "possible spam", "flagged as spam", "anti-spam",
    # the fast-path withheld it: the form addresses AI assistants (a screen for AI-completed applications)
    "addresses ai assistants",
    # a fast-path submit with no confirmation may still have gone through: never re-apply blind
    "submit unknown",
    # the fast-path's gate withheld it (a field only the candidate can answer, or a failed check): the
    # agent has no such gate and would simply pick something — these go to the candidate, not the agent
    "fast-path not safe",
    # the candidate's own decision to skip roles asking something the candidate will not answer (e.g. a US state)
    "skipped by your decision",
)
_na = {r.get("external_apply_url"): (r.get("reason") or "").lower()
       for r in json.load(open("not_applied_jobs.json"))}
DEAD = {"https://jobs.ashbyhq.com/cursor/3e35f887-04cb-45c7-9f49-63c9addf1c74"}
for u, reason in _na.items():
    if any(k in reason for k in _SKIP_REASONS):
        DEAD.add(u)
# Email-gated postings (Greenhouse's "we emailed you a code" wall) are a SEPARATE case: they are
# passable, but only when fetch_email_code is armed — which needs emailAppPassword in config.
# While that is unset the agent fills the entire form and then dies at the gate, ~$0.75 a time,
# every single run (extend and nex have each burned this twice). Skip them ONLY while the unlock
# is missing; setting emailAppPassword automatically puts them back in the pool.
_EMAIL_GATE = ("email verification", "verification code", "emailed code", "verify your email",
               "email-verification", "blocked by an email")
_gated = 0
if not cfg.get("emailAppPassword"):
    for u, reason in _na.items():
        if any(k in reason for k in _EMAIL_GATE) and u not in DEAD:
            DEAD.add(u); _gated += 1

print(f"[skip-cache] {len(DEAD)} URLs blacklisted from past dead/blocked attempts"
      + (f" (incl. {_gated} email-gated — set emailAppPassword to re-enable them)" if _gated else ""))

# onlyRolesOpenToIndia (config): PAUSE roles restricted to somewhere other than India — the same rule as the
# fast-path (gh_fastpath.india_open), and roles it paused. Reversible: flip the flag and they return.
if cfg.get("onlyRolesOpenToIndia"):
    import gh_fastpath as _g
    _paused = {u for u, reason in _na.items() if _g.PAUSED_TAG in reason}
    DEAD |= _paused
    print(f"[india-only] onlyRolesOpenToIndia on: {len(_paused)} paused roles held back")

store = json.load(open("external_jobs.json"))
cand = [j for j in store
        if j.get("external_apply_url") not in DEAD and (j.get("company") or "").lower() not in SKIP_CO
        and a.detect_ats(j.get("external_apply_url", "")) in NOGATE
        and remote(j) and CORE.search(j.get("title", "") or "")
        and not NON_IC.search(j.get("title", "") or "")
        and not (cfg.get("onlyRolesOpenToIndia")
                 and __import__("gh_fastpath").india_open_role(j.get("location"), j.get("title")) is False)]

# Live-check: drop dead/closed postings BEFORE the expensive LLM apply (~$0.8 saved per dead
# posting). Ashby is an SPA (a closed posting still returns 200) so it is checked via its board
# API — membership = live. Greenhouse uses its board API the same way (its HTML host throttles
# bursts and lies about deaths). Only Lever still falls back to a paced HTTP fetch.
#
# A posting counts as DEAD only on a definitive 404/410, or explicit dead-text on a 200 page.
# 403/406/429/5xx are anti-bot, rate-limit or outage responses — NOT evidence a posting closed.
# Greenhouse answers 403/406 to burst traffic, so the old `status_code >= 400 -> dead` rule
# pruned LIVE jobs (verified: URLs that 403'd under a 24-thread burst returned 200 when paced).
# Unknown now means KEEP, and let the agent decide.
if os.environ.get("LIVECHECK", "1") == "1":
    import concurrent.futures, functools, random, threading, time
    import requests

    _DEADTXT = ("no longer available", "no longer accepting", "couldn't find", "could not find",
                "posting has closed", "position has been filled", "job is closed",
                "this job is no longer", "page not found")
    _DEAD_STATUS = {404, 410}                      # definitive — the posting is gone
    _THROTTLE_STATUS = {403, 406, 429, 451, 503}   # anti-bot / rate-limit / outage -> unknown
    _HEADERS = {
        "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
        "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
                   "image/webp,*/*;q=0.8"),
        "Accept-Language": "en-US,en;q=0.9",
        "Upgrade-Insecure-Requests": "1",
    }
    # Bursting is what trips the throttle, so HTTP checks run at low concurrency with jitter.
    # If we get throttled anyway, the breaker stops checking altogether (everything remaining is
    # kept) rather than hammering a board that has already stopped answering honestly.
    _HTTP_WORKERS = int(os.environ.get("LIVECHECK_WORKERS", "5"))
    _BREAKER_AT = int(os.environ.get("LIVECHECK_BREAKER", "15"))
    _stats = {"live": 0, "dead": 0, "throttled": 0, "error": 0, "unchecked": 0}
    _lock = threading.Lock()
    _breaker = threading.Event()
    _session = requests.Session()

    def _bump(k):
        with _lock:
            _stats[k] += 1

    @functools.lru_cache(maxsize=512)
    def _ashby_live_ids(org):
        # Ashby's board API lists exactly the CURRENTLY-LIVE postings — membership = live.
        try:
            r = requests.get(f"https://api.ashbyhq.com/posting-api/job-board/{org}",
                             timeout=12, headers=_HEADERS)
            if r.status_code in (404, 410):
                return frozenset()  # board gone -> all its postings are dead
            if r.status_code != 200:
                return None  # genuinely unknown (throttle/outage) -> don't prune
            return frozenset(str(x.get("id")) for x in r.json().get("jobs", []))
        except Exception:
            return None

    _GH_URL = re.compile(r"greenhouse\.io/(?:embed/job_app\?for=)?([^/?]+)/jobs/(\d+)")

    @functools.lru_cache(maxsize=512)
    def _greenhouse_live_ids(token):
        # Greenhouse's job-boards.* HTML host throttles bursts with 403/406, which says nothing
        # about whether a posting is open. Its BOARD API (the same host the collector already
        # uses) is not throttled and lists exactly the live postings for a board — so ONE cheap
        # call per COMPANY replaces one HTTP fetch per posting, and it is authoritative.
        try:
            r = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs",
                             timeout=20, headers=_HEADERS)
            if r.status_code in (404, 410):
                # The whole BOARD is gone (company removed it / token retired). That is
                # definitive, not unknown: every posting under this token is dead, so return an
                # empty set and let membership prune them all. Treating it as "unknown" made the
                # agent pay ~$0.16 per posting to rediscover the same dead board.
                return frozenset()
            if r.status_code != 200:
                return None  # genuinely unknown (throttle/outage) -> don't prune
            return frozenset(str(x.get("id")) for x in r.json().get("jobs", []))
        except Exception:
            return None

    def _http_live(u):
        if _breaker.is_set():
            _bump("unchecked")
            return True
        time.sleep(random.uniform(0.25, 0.75))  # pace so we don't trip the board's rate limiter
        try:
            r = _session.get(u, timeout=12, headers=_HEADERS, allow_redirects=True)
        except Exception:
            _bump("error")
            return True
        sc = r.status_code
        if sc in _DEAD_STATUS:
            _bump("dead")
            return False
        if sc in _THROTTLE_STATUS or sc >= 500:
            with _lock:
                _stats["throttled"] += 1
                if _stats["throttled"] >= _BREAKER_AT:
                    _breaker.set()
            return True   # throttled != dead
        if sc >= 400:
            _bump("error")
            return True
        if any(t in r.text.lower()[:8000] for t in _DEADTXT):
            _bump("dead")
            return False
        _bump("live")
        return True

    def _live(j):
        u = j.get("external_apply_url", "")
        ats = a.detect_ats(u)
        if ats == "ashby":
            m = re.search(r"ashbyhq\.com/([^/]+)/([0-9a-fA-F-]{8,})", u)
            if not m:
                _bump("unchecked")
                return True
            ids = _ashby_live_ids(m.group(1))
            if ids is None:
                _bump("unchecked")
                return True
            ok = m.group(2) in ids
            _bump("live" if ok else "dead")
            return ok
        if ats == "greenhouse":
            m = _GH_URL.search(u)
            if m:
                ids = _greenhouse_live_ids(m.group(1))
                if ids is None:
                    _bump("unchecked")
                    return True
                ok = m.group(2) in ids
                _bump("live" if ok else "dead")
                return ok
            return _http_live(u)  # unusual URL shape -> fall back to the HTTP check
        if ats != "lever":
            _bump("unchecked")
            return True  # unknown ATS — let the agent try
        return _http_live(u)

    before = len(cand)
    # Warm the Ashby org cache first so N postings at one org cost ONE API call, not N.
    _orgs = {m.group(1) for j in cand
             if (m := re.search(r"ashbyhq\.com/([^/]+)/", j.get("external_apply_url", "")))}
    if _orgs:
        print(f"[livecheck] querying {len(_orgs)} Ashby boards via board API ...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(_ashby_live_ids, _orgs))
    _gh_tokens = {m.group(1) for j in cand
                  if (m := _GH_URL.search(j.get("external_apply_url", "")))}
    if _gh_tokens:
        print(f"[livecheck] querying {len(_gh_tokens)} Greenhouse boards via board API ...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(_greenhouse_live_ids, _gh_tokens))
    with concurrent.futures.ThreadPoolExecutor(max_workers=_HTTP_WORKERS) as ex:
        keep = list(ex.map(_live, cand))
    cand = [j for j, ok in zip(cand, keep) if ok]
    print(f"[livecheck] {before} -> {len(cand)} candidates | {_stats['dead']} dead pruned, "
          f"{_stats['live']} confirmed live, {_stats['throttled']} throttled-kept, "
          f"{_stats['error']} error-kept, {_stats['unchecked']} unchecked")
    if _breaker.is_set():
        print(f"[livecheck] ! breaker tripped after {_stats['throttled']} throttled responses — "
              "remaining postings kept UNCHECKED (the board was rate-limiting, not reporting deaths)")
cand.sort(key=lambda j: (ATS_RANK.get(a.detect_ats(j["external_apply_url"]), 2),
                         0 if ML.search(j.get("title", "") or "") else 1, j.get("company", "")))

LIMIT = int(os.environ.get("LIMIT", "30"))
args = types.SimpleNamespace(submit=True, limit=LIMIT, max_steps=75, jobs_file=None)
asyncio.run(a.apply_all(cand, cfg, args))
