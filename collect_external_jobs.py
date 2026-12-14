#!/usr/bin/env python3
"""
Logged-out external job collector.

Collects EXTERNAL-apply jobs (jobs that apply on a company ATS — Workday,
Greenhouse, Lever, Ashby, JazzHR, company career sites, etc.) using JobSpy,
WITHOUT logging into any account. Because nothing here authenticates against
LinkedIn, it generates ZERO personalization signal and cannot affect your
LinkedIn job recommendations.

Why not LinkedIn? LinkedIn hides the real off-site apply URL from logged-out
users (it's gated behind a sign-in wall), so a logged-out LinkedIn scrape can
tell you a job is "external" but cannot give you the company ATS URL. Indeed
(and some other boards) expose the real `job_url_direct` logged-out, which is
exactly what an auto-apply browser agent needs. So Indeed is the default source.

Output: a JSON array of jobs, each with `external_apply_url`, ready to feed to a
browser-use / agentic apply tool (see apply_with_browser_use.py).

Run:  python collect_external_jobs.py
Config: reuses config.yaml (positions, locations, filters, blacklists, AI fit).
"""
import os
import re
import csv
import json
import yaml
import time
import random
import html
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode, unquote
from concurrent.futures import ThreadPoolExecutor

import requests
import prefs                                   # where the candidate works (remote / on-site cities)
import events as ev                            # the dashboard's Activity record (no-op on the command line)
import pandas as pd
from jobspy import scrape_jobs

# Reuse the same AI job-fit evaluator/prompt as the Easy Apply bot (optional).
try:
    from ai_fit import AIResponseGenerator
except Exception:
    AIResponseGenerator = None


# Columns for ai_filter_audit.csv. Now includes the model's reasoning and the
# judged job description so SKIP/APPLY verdicts can be audited or re-judged later.
AI_AUDIT_COLUMNS = ["timestamp", "verdict", "title", "company", "location",
                    "search_term", "url", "reason", "desc_chars", "description"]


# JobSpy boards that expose the real company apply URL (job_url_direct) to
# logged-out requests. LinkedIn is intentionally NOT default (see module docstring).
JOBSPY_SOURCES = {"indeed", "linkedin", "glassdoor", "zip_recruiter", "google"}

# Remote-only job-board public APIs (no login, no anti-bot). These return the
# board's own LISTING url (a public page with an Apply button the agent clicks
# through), not always a direct ATS url — but they massively expand the remote pool.
API_SOURCES = {"remotive", "remoteok", "arbeitnow", "workable_search", "jobgether", "remoterocketship"}
REMOTE_ONLY_SOURCES = {"remotive", "remoteok", "arbeitnow", "jobgether", "remoterocketship"}

# Keyless ATS company-board feeds — discovery straight from each company's own
# ATS, returning DIRECT apply URLs. Iterates a company-token list (ats_companies.json).
# This is the highest-yield clean-URL source: each board has dozens-hundreds of roles.
# Most company *career sites* are just a front-end over one of these ATSes.
ATS_SOURCES = {"greenhouse", "lever", "ashby", "smartrecruiters", "recruitee", "breezy", "workable", "bamboohr"}
# sources that find COMPANIES, not postings: their boards are added to the board list and scanned like the rest
DISCOVERY_SOURCES = {"hn_hiring", "vc_boards"}   # vc_boards: VC portfolio job boards (vc_boards.py), 

# a link to a job or a board on the four big ATSs -> (platform, board token). Used to grow the board list from every
# link a round sees (the store alone linked 59 boards that were not scanned, Hacker News 33 more)
_BOARD_LINKS = [
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_(?:app|board)\?for=)?([A-Za-z0-9_-]+)", re.I)),
    ("lever", re.compile(r"jobs\.(?:eu\.)?lever\.co/([A-Za-z0-9_.-]+)", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)", re.I)),
    ("workable", re.compile(r"apply\.workable\.com/([A-Za-z0-9_-]+)", re.I)),
]
_NOT_A_BOARD = {"embed", "jobs", "api", "j", "search", "v1", "posting-api", "careers", "apply", "static", "assets"}
# a Hacker News "Who is hiring?" post that is remote only for one region (not for someone in India)
_HN_REGION_ONLY = re.compile(
    r"remote\s*[(\[]?\s*(?:-\s*)?(?:us|usa|u\.s\.a?\.?|united states|north america|americas?|eu|europe|uk|canada|"
    r"us\s*(?:/|&|and|or)\s*canada|emea|latam)\b(?!\s*(?:/|&|,|or|and)\s*(?:asia|apac|india|global|worldwide|anywhere))|"
    r"\b(?:us|usa|u\.s\.|eu|uk|canada)[- ](?:only|based)\b|must (?:be|reside|live) in (?:the )?(?:us|usa|united states|eu|"
    r"europe|uk|canada)", re.I)


def board_of(url):
    """(platform, board token) of a link to a Greenhouse / Lever / Ashby / Workable job or board, else None."""
    for plat, rx in _BOARD_LINKS:
        m = rx.search(str(url or ""))
        if m and m.group(1).lower() not in _NOT_A_BOARD:
            return plat, unquote(m.group(1))
    return None


def _board_exists(plat, token):
    """The board answers. Workable is never probed (it blocks bursts for a day): its paced scan finds a dead one."""
    if plat == "workable":
        return True
    url = {"greenhouse": f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs",
           "lever": f"https://api.lever.co/v0/postings/{token}?mode=json&limit=1",
           "ashby": f"https://api.ashbyhq.com/posting-api/job-board/{token}"}[plat]
    try:
        return requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"}).status_code == 200
    except requests.RequestException:
        return False

# DISCOVERY_SOURCES was missing here, so "hn_hiring" was filtered out of every round's sources and the
# Hacker News "Who is hiring?" discovery never ran (0 of 59 collect logs). Its Oct + Nov threads: 137 remote posts.
SUPPORTED_SOURCES = JOBSPY_SOURCES | API_SOURCES | ATS_SOURCES | DISCOVERY_SOURCES

# Keep only engineering / AI-relevant roles from untargeted feed/ATS sources
# BEFORE the AI filter, to avoid spending LLM calls on obvious non-fits. Broad on
# purpose — includes AI-lab titles like "Member of Technical Staff" and "Research".
_RELEVANCE_RE = re.compile(
    r"\b(engineer|developer|machine learning|ml|ai|a\.i\.|llm|software|backend|"
    r"full[\s-]?stack|platform|applied scientist|data scientist|mlops|research|"
    r"member of technical staff|technical staff|infrastructure|forward deployed|"
    r"architect|nlp|computer vision|deep learning|founding|sde|swe)\b", re.I)

# Map config jobTypes -> JobSpy job_type (JobSpy accepts a single value).
JOB_TYPE_MAP = {
    "full-time": "fulltime",
    "part-time": "parttime",
    "contract": "contract",
    "temporary": "contract",
    "internship": "internship",
}

# Map config date window -> hours_old (None = no recency filter).
DATE_TO_HOURS = {"24 hours": 24, "week": 168, "month": 720, "all time": None}


_ELIGIBILITY_LINE = None
_TITLE_OK = None


# SmartRecruiters' list endpoint has no job text, so its jobs were judged on a one-line stub ("<title>. Function:
# Quality Assurance. ...": median 131 characters, ). Amberworks's "Senior Engineer - QMPP (Quality Management
# for product in production)" passed the fit check that way and was sent. The posting endpoint has the full ad: it is
# fetched once per posting (title-rule matches only), cached by posting id, at most SR_DETAIL_MAX new per collection.
SR_DESC_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "sr_descriptions.json")
SR_DETAIL_MAX = 300
SR_DETAIL_GAP = 0.35          # seconds between posting fetches across ALL board threads (no bursts at SmartRecruiters)
_sr_lock = __import__("threading").Lock()
_sr_cache = None
_sr_fetched = 0
_sr_next = 0.0


def _sr_text(job_ad):
    secs = (job_ad or {}).get("sections") or {}
    parts = []
    for k in ("jobDescription", "qualifications", "additionalInformation", "companyDescription"):
        sec = secs.get(k) or {}
        body = re.sub(r"<[^>]+>", " ", html.unescape(sec.get("text") or ""))
        body = re.sub(r"[ \t\r\f\v]+", " ", re.sub(r"\n\s*\n+", "\n", body)).strip()
        if body:
            parts.append(f"{sec.get('title') or k}:\n{body}")
    return "\n\n".join(parts)[:15000]


def sr_description(token, pid):
    """The posting's full text (cached), or None when it cannot be had now (the stub stays)."""
    global _sr_cache, _sr_fetched
    with _sr_lock:
        if _sr_cache is None:
            try:
                _sr_cache = json.load(open(SR_DESC_FILE, encoding="utf-8"))
            except (OSError, ValueError):
                _sr_cache = {}
        if pid in _sr_cache:
            return _sr_cache[pid] or None
        if _sr_fetched >= SR_DETAIL_MAX:
            return None
        _sr_fetched += 1
        global _sr_next
        wait = max(0.0, _sr_next - time.time())
        _sr_next = max(_sr_next, time.time()) + SR_DETAIL_GAP
    try:
        time.sleep(wait)
        r = requests.get(f"https://api.smartrecruiters.com/v1/companies/{token}/postings/{pid}", timeout=20,
                         headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            return None
        text = _sr_text(r.json().get("jobAd"))
    except Exception:
        return None
    with _sr_lock:
        _sr_cache[pid] = text
    return text or None


def sr_save():
    with _sr_lock:
        if _sr_cache is None:
            return
        os.makedirs(os.path.dirname(SR_DESC_FILE), exist_ok=True)
        tmp = SR_DESC_FILE + ".tmp"
        json.dump(_sr_cache, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
        os.replace(tmp, SR_DESC_FILE)


def _apply_title_ok(title):
    """The apply step's own title rule (gh_filler.title_ok): a job it would never apply to is not worth an AI check."""
    global _TITLE_OK
    if _TITLE_OK is None:
        try:
            import gh_filler
            _TITLE_OK = gh_filler.title_ok
        except Exception:
            _TITLE_OK = lambda t: True
    return _TITLE_OK(title)


def _fit_excerpt(desc, head=3500, extra=1200):
    """What the fit filter needs, at ~half the tokens (descriptions averaged 7.9k chars): the first `head`
    chars + any later lines about location / eligibility / visas, which often sit at the very end."""
    import re as _re
    global _ELIGIBILITY_LINE
    if len(desc) <= head + extra:
        return desc
    if _ELIGIBILITY_LINE is None:
        _ELIGIBILITY_LINE = _re.compile(r"remote|locat|based in|reside|countr|time ?zone|visa|sponsor|authori[sz]|"
                                        r"eligib|relocat|on-?site|hybrid|office|\bus\b|united states|europe|india", _re.I)
    tail = [ln.strip() for ln in _re.split(r"[\n\r]+|(?<=[.!?])\s+", desc[head:]) if _ELIGIBILITY_LINE.search(ln)]
    return desc[:head] + "\n[...]\n" + " ".join(tail)[:extra]


class ExternalJobCollector:
    def __init__(self, parameters):
        self.params = parameters
        self.positions = parameters.get("positions", []) or []
        self.locations = parameters.get("locations", []) or []
        self.distance = parameters.get("distance", 25)
        self.is_remote = bool(parameters.get("remote", False))
        # Location filter for ATS feeds. Each job's location text is matched against
        # these keywords; "remote" honors the board's remote flag. Empty list = accept all.
        # e.g. ["remote"]  or  ["hyderabad", "bangalore", "bengaluru", "remote"].
        self.location_keywords = [str(k).strip().lower() for k in (parameters.get("locationKeywords") or ["remote"]) if str(k).strip()]

        # Collection sources (logged-out). Default: Indeed (gives real ATS URLs).
        self.sources = [s for s in (parameters.get("sources") or ["indeed"])
                        if s in SUPPORTED_SOURCES]
        if not self.sources:
            self.sources = ["indeed"]

        self.results_wanted = int(parameters.get("resultsWantedPerSearch", 30))
        self.country_indeed = parameters.get("countryIndeed", "USA")
        self.job_type = self._resolve_job_type(parameters.get("jobTypes", {}) or {})
        self.hours_old = self._resolve_hours_old(parameters.get("date", {}) or {})

        # Blacklists
        self.company_blacklist = [c.lower() for c in (parameters.get("companyBlacklist") or [])]
        self.title_blacklist = [t.lower() for t in (parameters.get("titleBlacklist") or [])]

        # Output
        out_dir = parameters.get("outputFileDirectory", "./")
        self.json_output_file = os.path.join(
            out_dir, parameters.get("jsonOutputFile", "external_jobs.json"))

        # Optional company-size filter (uses scraped employee counts — NO page visits)
        self.enable_company_size_filter = bool(parameters.get("enableCompanySizeFilter", False))
        self.company_size_filter = parameters.get("companySizeFilter", {}) or {}

        # onlyRolesOpenToIndia: 70% of what the 'remote' sweep kept was restricted to the US/EU — paid for,
        # then never applied to. Explicitly-elsewhere roles are dropped BEFORE the LLM filter, and the filter
        # is told to SKIP bare-"Remote" roles whose description pins them to another country.
        self.india_only = bool(parameters.get("onlyRolesOpenToIndia", False))
        if self.india_only:
            jp = dict(parameters.get("jobPreferences") or {})
            if prefs.remote_only(parameters):
                where = ("\n\nLOCATION (hard rule): the candidate works ONLY remotely from India and will not relocate. "
                         "SKIP if the posting requires living or working in a specific country other than India (e.g. "
                         "'US only', 'must be based in the EU', 'US work authorization required', on-site abroad). "
                         "Worldwide / anywhere / APAC / India-eligible remote roles are fine.")
            else:
                # the remote-only paragraph above was still appended after the candidate opened office roles in
                # Bangalore / Hyderabad ; the model got two opposite rules and skipped Stripe, Notion's
                # FDE (Hyderabad), PayPal, Visa ... as "on-site; candidate is remote-only". It follows prefs now.
                towns = " or ".join(c.title() for c in prefs.cities(parameters)) or "the candidate's chosen cities"
                where = ("\n\nLOCATION (hard rule; the code has ALREADY checked the listed location, so do not re-litigate "
                         f"it): the candidate accepts {prefs.label(parameters)}, India. An on-site role in {towns} "
                         f"(any number of office days, including 5 days a week) is an APPLY. A hybrid role in {towns} is "
                         "an APPLY. A remote role is an APPLY. Bengaluru = Bangalore; Secunderabad / HITEC City = "
                         "Hyderabad. SKIP for location ONLY when the posting requires working from a DIFFERENT city "
                         "(Pune, Chennai, Mumbai, Gurgaon, Noida, Delhi...) or another country, or requires living "
                         "outside India ('US only', 'must be based in the EU', 'US work authorization required').")
            jp["criteria"] = (jp.get("criteria") or "") + where
            parameters = {**parameters, "jobPreferences": jp}

        # Optional AI job-fit filtering (reuses the Easy Apply bot's evaluator/prompt)
        self.evaluate_job_fit = bool(parameters.get("evaluateJobFit", False))
        self.ai = None
        if self.evaluate_job_fit and AIResponseGenerator is not None and parameters.get("openaiApiKey"):
            uploads = parameters.get("uploads", {}) or {}
            self.ai = AIResponseGenerator(
                api_key=parameters.get("openaiApiKey", ""),
                personal_info=parameters.get("personalInfo", {}) or {},
                experience=parameters.get("experience", {}) or {},
                languages=parameters.get("languages", {}) or {},
                resume_path=uploads.get("resume", None),
                text_resume_path=parameters.get("textResume", None),
                debug=bool(parameters.get("debug", False)),
                # Configurable so big runs can use a cheaper model (e.g. gpt-4o-mini).
                job_fit_model=parameters.get("jobFitModel", "gpt-4.1"),
                # Per-user fit criteria (config jobPreferences.criteria) — no code edits.
                job_preferences=dict(parameters.get("jobPreferences", {}) or {},
                                     maxRequiredYears=parameters.get("maxRequiredYears") or 5),
            )
        # Audit log of every AI verdict so we can monitor the filter's accuracy.
        out_dir2 = parameters.get("outputFileDirectory", "./")
        self.ai_audit_file = os.path.join(out_dir2, "ai_filter_audit.csv")
        self._ai_audit_init = False

        # Company tokens for keyless ATS feeds (greenhouse/lever/ashby).
        self.ats_companies = self._load_ats_companies(parameters.get("atsCompaniesFile", "ats_companies.json"))
        # Concurrency for the AI fit filter (parallel OpenAI calls).
        self.ai_workers = int(parameters.get("aiWorkers", 12))
        # Concurrency for ATS board fetching (parallel HTTP to greenhouse/lever/etc.).
        self.ats_workers = int(parameters.get("atsWorkers", 12))

    def discover_boards(self, urls, via="links"):
        """Company boards (Greenhouse / Lever / Ashby / Workable) linked from postings, Hacker News or the store that are
        not in the board list yet: checked to exist, then added for good — every role of theirs is scanned from now
        on, with the usual filters. The current employer / excluded companies are never added."""
        try:
            import gh_filler
            excluded = gh_filler._excluded_companies(self.params)
            is_excl = lambda u, t: gh_filler.is_excluded(u, t, excluded)
        except Exception:
            is_excl = lambda u, t: False
        have = {p: {str(t).lower() for t in self.ats_companies.get(p, [])} for p, _ in _BOARD_LINKS}
        cand, seen = {}, set()
        for u in urls:
            b = board_of(u)
            if not b or (b[0], b[1].lower()) in seen or b[1].lower() in have[b[0]] or is_excl(str(u), b[1]):
                continue
            seen.add((b[0], b[1].lower()))         # one board per name whatever its case ("Mastra" == "mastra")
            cand[(b[0], b[1].lower() if b[0] != "ashby" else b[1])] = str(u)
        if not cand:
            return []
        with ThreadPoolExecutor(max_workers=8) as ex:
            alive = list(ex.map(lambda b: _board_exists(*b), cand))
        added = [b for b, ok in zip(cand, alive) if ok]
        if not added:
            return []
        for plat, tok in added:
            self.ats_companies.setdefault(plat, []).append(tok)
        path = self.params.get("atsCompaniesFile", "ats_companies.json")
        try:                      # the file keeps its other keys (_comment); written whole, then swapped in
            data = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {}
            for plat, tok in added:
                lst = data.setdefault(plat, [])
                if tok not in lst:
                    lst.append(tok)
            json.dump(data, open(path + ".tmp", "w", encoding="utf-8"), indent=1)
            os.replace(path + ".tmp", path)
            log = json.load(open("discovered_boards.json", encoding="utf-8")) if os.path.exists("discovered_boards.json") else {}
            for plat, tok in added:
                log.setdefault(f"{plat}:{tok}", {"first_seen": datetime.now().strftime("%Y-%m-%d %H:%M"), "via": via,
                                                 "link": cand[(plat, tok)][:300]})
            json.dump(log, open("discovered_boards.json.tmp", "w", encoding="utf-8"), indent=1)
            os.replace("discovered_boards.json.tmp", "discovered_boards.json")
        except Exception as e:
            print(f"  ! could not save the new boards ({type(e).__name__}: {e})")
        return added

    def _fetch_hn_hiring(self, threads=2):
        """Hacker News "Ask HN: Who is hiring?" — the latest monthly threads, via the public Algolia API. Returns the
        links in posts that are REMOTE and not limited to the US / EU / UK / Canada, the number of such posts and the
        thread titles. Used to discover company boards (Ashby-heavy startups); their roles come from the board scan."""
        api = "https://hn.algolia.com/api/v1"
        hits = requests.get(f"{api}/search_by_date", params={"tags": "story,author_whoishiring", "hitsPerPage": 8},
                            timeout=30).json().get("hits", [])
        stories = [h for h in hits if "who is hiring" in (h.get("title") or "").lower()][:threads]
        links, posts = [], 0
        for h in stories:
            item = requests.get(f"{api}/items/{h['objectID']}", timeout=60).json()
            for k in item.get("children") or []:
                t = html.unescape(k.get("text") or "")
                if not re.search(r"\bremote\b", t, re.I) or _HN_REGION_ONLY.search(t):
                    continue
                posts += 1
                links += re.findall(r'href="([^"]+)"', t)
        return links, posts, [h.get("title") for h in stories]

    @staticmethod
    def _load_ats_companies(path):
        try:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return {k: v for k, v in data.items() if isinstance(v, list)}
        except Exception as e:
            print(f"  ! could not load ATS companies file ({e})")
        return {}

    # ----- config resolution helpers -----
    @staticmethod
    def _resolve_job_type(job_types):
        for key, enabled in job_types.items():
            if enabled and key in JOB_TYPE_MAP:
                return JOB_TYPE_MAP[key]
        return None

    @staticmethod
    def _resolve_hours_old(date_table):
        for key, enabled in date_table.items():
            if enabled and key in DATE_TO_HOURS:
                return DATE_TO_HOURS[key]
        return None

    # ----- company size (from scraped employee count, no navigation) -----
    @staticmethod
    def _employees_from_text(text):
        """Return the first employee count in the text (the lower bound of a range).

        Handles "201-500", "5001-10000 employees", "10,001+", "51-200 employees".
        """
        if not text:
            return None
        numbers = re.findall(r"\d+", str(text).replace(",", ""))
        return int(numbers[0]) if numbers else None

    def _passes_company_size(self, num_employees_text):
        if not self.enable_company_size_filter:
            return True
        n = self._employees_from_text(num_employees_text)
        if n is None:
            # company boards (Greenhouse, Lever, Ashby ...) never state a size: excluding every unknown would
            # drop almost all of them, so unknown sizes are KEPT unless companySizeIncludeUnknown is false
            return bool(self.params.get("companySizeIncludeUnknown", True))
        ranges = {
            "startup": (1, 10), "small": (11, 50), "medium": (51, 200),
            "mediumLarge": (201, 500), "large": (501, 1000),
            "veryLarge": (1001, 5000), "enterprise": (5001, 10000),
            "megaCorp": (10001, float("inf")),
        }
        for key, (lo, hi) in ranges.items():
            if self.company_size_filter.get(key, False) and lo <= n <= hi:
                return True
        return False

    # ----- blacklist -----
    def _is_blacklisted(self, title, company):
        title_l = (title or "").lower()
        company_l = (company or "").lower()
        if any(c and c in company_l for c in self.company_blacklist):
            return True
        title_words = title_l.split()
        if any(w in title_words for w in self.title_blacklist):
            return True
        return False

    # ----- scraping -----
    def _scrape_one(self, source, term, location):
        kwargs = dict(
            site_name=[source],
            search_term=term,
            location=location,
            distance=self.distance,
            # a city search (office / hybrid setups, ) is not limited to remote roles
            is_remote=self.is_remote and (prefs.remote_only(self.params) or not prefs.cities_in(location or "")),
            results_wanted=self.results_wanted,
            hours_old=self.hours_old,
            description_format="markdown",
            verbose=0,
        )
        if self.job_type:
            kwargs["job_type"] = self.job_type
        if source in ("indeed", "glassdoor"):
            kwargs["country_indeed"] = self.country_indeed
        if source == "linkedin":
            # Needed to populate descriptions (LinkedIn still won't expose ATS URL).
            kwargs["linkedin_fetch_description"] = True
        if source == "google":
            kwargs["google_search_term"] = f"{term} jobs near {location}"
        return scrape_jobs(**kwargs)

    # Query params that break standalone rendering or are pure tracking noise.
    _DROP_QUERY_PARAMS = {"embed", "embed_js", "gh_src"}

    @classmethod
    def _clean_apply_url(cls, url):
        """Drop params like Ashby's `embed=js` (renders blank when opened directly)."""
        if not url:
            return url
        try:
            parts = urlsplit(url)
            kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                    if k.lower() not in cls._DROP_QUERY_PARAMS]
            return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))
        except Exception:
            return url

    _SHORT_LINK_HOSTS = ("grnh.se",)          # Greenhouse share links -> the real board URL the fast path parses

    _short_cache = None                        # short link -> resolved URL (logs/short_links_cache.json)

    @classmethod
    def _prefetch_short_links(cls, urls):
        """Resolve every NEW share link at once, 12 at a time, and remember them across runs : one by one,
        and again for every row seen before, the 400-deep Indeed searches spent 15+ minutes on grnh.se HEAD requests."""
        path = os.path.join("logs", "short_links_cache.json")
        if cls._short_cache is None:
            try:
                cls._short_cache = json.load(open(path, encoding="utf-8"))
            except (OSError, ValueError):
                cls._short_cache = {}
        todo = sorted({u for u in urls if u and urlsplit(u).netloc.lower() in cls._SHORT_LINK_HOSTS
                       and u not in cls._short_cache})
        if not todo:
            return
        def one(u):
            try:
                r = requests.head(u, allow_redirects=True, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
                return u, cls._clean_apply_url(r.url) or u
            except Exception:
                return u, None                     # not cached: tried again next run
        print(f"[collect] resolving {len(todo)} new share links ...", flush=True)
        with ThreadPoolExecutor(max_workers=12) as ex:
            for u, v in ex.map(one, todo):
                if v:
                    cls._short_cache[u] = v
        try:
            os.makedirs("logs", exist_ok=True)
            tmp = f"{path}.{os.getpid()}.tmp"
            json.dump(cls._short_cache, open(tmp, "w", encoding="utf-8"))
            os.replace(tmp, path)
        except OSError:
            pass

    @classmethod
    def _resolve_short_link(cls, url):
        if cls._short_cache and url in cls._short_cache:
            return cls._short_cache[url]
        try:
            if url and urlsplit(url).netloc.lower() in cls._SHORT_LINK_HOSTS:
                r = requests.head(url, allow_redirects=True, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
                return cls._clean_apply_url(r.url) or url
        except Exception:
            pass
        return url

    @staticmethod
    def _val(row, key):
        v = row.get(key)
        if v is None:
            return None
        try:
            if pd.isna(v):
                return None
        except (TypeError, ValueError):
            pass
        return v

    def _prepare_audit_file(self):
        """Ensure ai_filter_audit.csv exists with the CURRENT header. If an older,
        narrower audit file is present, archive it aside once so we never append
        rows under a mismatched header (which would corrupt the CSV schema)."""
        path = self.ai_audit_file
        if not os.path.exists(path) or os.path.getsize(path) == 0:
            with open(path, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(AI_AUDIT_COLUMNS)
            return
        with open(path, "r", encoding="utf-8", newline="") as f:
            header = f.readline().strip()
        if header != ",".join(AI_AUDIT_COLUMNS):
            backup = path[:-4] + "." + datetime.now().strftime("%Y%m%d-%H%M%S") + ".legacy.csv"
            os.rename(path, backup)
            print(f"  audit schema changed -> archived previous audit to {backup}")
            with open(path, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(AI_AUDIT_COLUMNS)

    def _audit_ai(self, verdict, title, company, location, term, url, description="", reason=""):
        """Append one AI verdict — with the model's reasoning and the judged job
        description — to a CSV so verdicts can be audited or re-judged later."""
        try:
            if not self._ai_audit_init:
                self._prepare_audit_file()
                self._ai_audit_init = True
            desc = (description or "").replace("\r", " ")
            with open(self.ai_audit_file, "a", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow([
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "APPLY" if verdict else "SKIP", title, company, location, term, url,
                    (reason or "")[:800], len(desc), desc[:4000]])
        except Exception as e:
            print(f"  ! could not write AI audit row: {e}")

    def _load_existing_records(self):
        """Load the existing store so runs ACCUMULATE (dedup across runs)."""
        if os.path.exists(self.json_output_file):
            try:
                with open(self.json_output_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    return data
            except Exception as e:
                print(f"  ! could not read existing store ({e}); starting fresh")
        return []

    def _load_rejected_keys(self):
        """URLs + (company, title) of jobs previously judged SKIP, from the audit CSV.
        The store (external_jobs.json) only holds ACCEPTED jobs, so without this the
        collector would re-collect and PAY TO RE-JUDGE every past rejection on each run.
        Loading them into the dedup set means a known reject is skipped in Pass 1 (free)."""
        urls, ct = set(), set()
        path = getattr(self, "ai_audit_file", "ai_filter_audit.csv")
        if not os.path.exists(path):
            return urls, ct
        try:
            with open(path, "r", encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    if (row.get("verdict") or "").strip().upper() != "SKIP":
                        continue
                    u = (row.get("url") or "").strip()
                    if u:
                        urls.add(u)
                    co = str(row.get("company") or "").lower().strip()
                    ti = str(row.get("title") or "").lower().strip()
                    if co or ti:
                        ct.add((co, ti))
        except Exception as e:
            print(f"  ! could not read reject cache ({e}); may re-judge past rejects")
        return urls, ct

    # ----- remote-only job-board APIs (no login / no anti-bot) -----
    @staticmethod
    def _api_record(source, jid, title, company, url, description, location="Remote", date_posted=None):
        return {
            "id": f"{source}-{jid}", "title": title, "company": company,
            "location": location or "Remote", "date_posted": date_posted,
            "is_remote": True, "job_level": None, "company_num_employees": None,
            "job_url_direct": url, "job_url": url,
            "company_url": None, "company_url_direct": None, "description": description,
        }

    def _fetch_remotive(self, terms):
        out = []
        for term in terms:
            try:
                r = requests.get("https://remotive.com/api/remote-jobs",
                                 params={"search": term, "limit": self.results_wanted}, timeout=30)
                jobs = r.json().get("jobs", [])
            except Exception as e:
                print(f"  ! remotive '{term}' failed: {e}")
                continue
            for j in jobs:
                out.append(self._api_record("remotive", j.get("id"), j.get("title"),
                           j.get("company_name"), j.get("url"), j.get("description"),
                           j.get("candidate_required_location"), j.get("publication_date")))
            time.sleep(random.uniform(0.5, 1.2))
        return out

    def _fetch_remoteok(self, terms):
        try:
            r = requests.get("https://remoteok.com/api", timeout=30, headers={"User-Agent": "Mozilla/5.0"})
            data = [x for x in r.json() if isinstance(x, dict) and x.get("position")]
        except Exception as e:
            print(f"  ! remoteok failed: {e}")
            return []
        out = []
        for j in data:
            title = j.get("position", "")
            if not _RELEVANCE_RE.search(f"{title} {' '.join(j.get('tags', []) or [])}"):
                continue
            out.append(self._api_record("remoteok", j.get("id") or j.get("slug"), title,
                       j.get("company"), j.get("url"), j.get("description"),
                       j.get("location"), j.get("date")))
        return out

    def _fetch_arbeitnow(self, terms):
        try:
            r = requests.get("https://www.arbeitnow.com/api/job-board-api", timeout=30)
            data = r.json().get("data", [])
        except Exception as e:
            print(f"  ! arbeitnow failed: {e}")
            return []
        out = []
        for j in data:
            if not j.get("remote"):
                continue
            title = j.get("title", "")
            if not _RELEVANCE_RE.search(title):
                continue
            out.append(self._api_record("arbeitnow", j.get("slug"), title,
                       j.get("company_name"), j.get("url"), j.get("description")))
        return out

    def _fetch_api_source(self, source):
        terms = list(dict.fromkeys(self.positions))  # dedup, keep order
        return {"remotive": self._fetch_remotive,
                "remoteok": self._fetch_remoteok,
                "arbeitnow": self._fetch_arbeitnow,
                "workable_search": self._fetch_workable_search,
                "jobgether": self._fetch_jobgether,
                "remoterocketship": self._fetch_remoterocketship}.get(source, lambda _t: [])(terms)

    def _fetch_jobgether(self, _terms):
        """Jobgether's India software-engineering listings, ONLY the offers that are open to India by their own
        country list and link to the employer's own form (see jobgether_jobs.py) — applied to on that form."""
        import jobgether_jobs as jg
        out = []
        for o, url in jg.india_remote_roles(title_ok=lambda t: bool(_RELEVANCE_RE.search(t))):
            loc = "Remote - India" if o.get("only_india") else "Remote - Worldwide (open to India)"
            desc = re.sub(r"<[^>]+>", " ", o.get("description") or "")
            out.append(self._api_record("jobgether", o.get("offer", url).rsplit("/", 1)[-1][:24], o.get("title", ""),
                                        o.get("company", ""), url, desc, loc, o.get("date")))
        return out

    def _fetch_remoterocketship(self, _terms):
        """Remote Rocketship's newest remote-and-open-to-India openings per title filter, ONLY full-time ones on an
        employer form the fast path fills (see remoterocketship_jobs.py) — applied to on that form."""
        import remoterocketship_jobs as rr
        out = []
        for o, url in rr.india_remote_roles(title_ok=lambda t: bool(_RELEVANCE_RE.search(t))):
            out.append(self._api_record("remoterocketship", url.rstrip("/").rsplit("/", 1)[-1][:40], o["title"],
                                        o["company"], url, o.get("description", ""), o.get("location"), o.get("date")))
        return out

    def _fetch_workable_search(self, _terms):
        """Every REMOTE Workable role located in India (jobs.workable.com search), mapped to the company's own
        apply page — see workable_jobs.py. Not term-driven: the whole remote-India set is swept (~40 pages) and
        cut by title, which finds more than per-term queries for a fraction of the requests."""
        import workable_jobs as wj
        out = []
        wp = {"remote": "remote", "onsite": "on_site", "hybrid": "hybrid"}
        for hit, url in wj.india_remote_jobs(title_ok=lambda t: bool(_RELEVANCE_RE.search(t)),
                                             workplaces=tuple(wp[m] for m in sorted(prefs.modes(self.params)) if m in wp),
                                             loc_ok=None if prefs.remote_only(self.params) else (lambda t: prefs.location_ok(self.params, t))):
            desc = wj.strip_html(" ".join(str(hit.get(k) or "") for k in ("description", "requirementsSection")))
            city = (hit.get("location") or {}).get("city") or ""
            out.append(self._api_record("workable", url.rstrip("/").rsplit("/", 1)[-1], hit.get("title", ""),
                                        (hit.get("company") or {}).get("title", ""), url, desc,
                                        f"{city + ', ' if city else ''}India"
                                        + {"remote": ", Remote", "hybrid": ", Hybrid"}.get(hit.get("workplace"), ""),
                                        (hit.get("created") or "")[:10]))
        return out

    # ----- keyless ATS company-board feeds (direct apply URLs) -----
    @staticmethod
    def _is_remote_text(text):
        return "remote" in str(text or "").lower()

    def _location_ok(self, text, explicit_remote=False):
        if not prefs.remote_only(self.params):        # on-site / hybrid in chosen cities (prefs.py)
            if "remote" in prefs.modes(self.params) and self._location_ok_remote(text, explicit_remote):
                return True                             # remote + office setups : remote roles as before
            return prefs.location_ok(self.params, text or "")
        return self._location_ok_remote(text, explicit_remote)

    def _location_ok_remote(self, text, explicit_remote=False):
        """True if a job's location matches configured locationKeywords.
        Empty keywords -> accept all. For the 'remote' keyword we key on the location
        TEXT (reliable); the source's is_remote flag is trusted ONLY when the location
        text is empty, because some ATS feeds set is_remote=True even for onsite roles
        (which would otherwise leak onsite jobs into a remote-only search)."""
        kws = self.location_keywords
        if not kws:
            return True
        t = str(text or "").lower()
        if "remote" in kws:
            # "Home based - Worldwide" is how Canonical (and others) label remote roles: 66 India-open
            # engineering roles there were dropped by a literal "remote" test 
            if any(w in t for w in ("remote", "anywhere", "work from home", "wfh", "home based", "home-based",
                                    "homebased", "telecommut")):
                return True
            if not t.strip() and explicit_remote:
                return True
        return any(k in t for k in kws)

    def _fetch_greenhouse(self, token):
        try:
            r = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs",
                             params={"content": "true"}, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 200:
                return []
            jobs = r.json().get("jobs", [])
        except Exception:
            return []
        out = []
        for j in jobs:
            loc = (j.get("location") or {}).get("name", "")
            title = j.get("title", "")
            if not self._location_ok(loc) or not _RELEVANCE_RE.search(title):
                continue
            out.append(self._api_record("greenhouse", j.get("id"), title, token,
                       j.get("absolute_url"), j.get("content", ""), loc, j.get("updated_at")))
        return out

    def _fetch_lever(self, slug):
        try:
            r = requests.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"},
                             timeout=30, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 200:
                return []
            data = r.json()
        except Exception:
            return []
        out = []
        for j in data:
            cats = j.get("categories", {}) or {}
            title = j.get("text", "")
            is_rem = (j.get("workplaceType", "") or "").lower() == "remote"
            # all its locations (Falconfield "Pune" + Bengaluru in allLocations) and the remote flag in the text
            locs = [cats.get("location", "") or ""] + [x for x in cats.get("allLocations") or [] if isinstance(x, str)]
            loc = self._flag_remote("; ".join(dict.fromkeys(x for x in locs if x)), is_rem)
            if not self._location_ok(loc, explicit_remote=is_rem) or not _RELEVANCE_RE.search(title):
                continue
            # descriptionPlain is only the intro (65 Lever jobs had none at all); the requirements ("5+
            # years ...") sit in `lists` and `additionalPlain` of the same answer
            parts = [j.get("descriptionPlain") or ""]
            for li in j.get("lists") or []:
                body = re.sub(r"<li[^>]*>", "\n- ", li.get("content") or "")
                body = html.unescape(re.sub(r"<[^>]+>", " ", body))
                body = re.sub(r"[ \t]+", " ", body).strip()
                parts.append((li.get("text") or "") + ":\n" + body)
            parts.append(j.get("additionalPlain") or "")
            out.append(self._api_record("lever", j.get("id"), title, slug,
                       j.get("hostedUrl"), "\n\n".join(x for x in parts if x.strip()), loc, j.get("createdAt")))
        return out

    @staticmethod
    def _flag_remote(text, flagged):
        """Ashby / Lever mark remote roles in a field (workplaceType), and the location text often says
        only "India" or "APAC" (Zapier "Sr. Backend Engineer": location "India", workplaceType Remote). The text test
        dropped ~100 India-open remote roles across our boards. A flagged role's stored location gets "(Remote)", so
        every later step (location filter, India-openness check, form answers) sees a remote role."""
        t = str(text or "").strip()
        if not flagged or re.search(r"remote|anywhere|work from home|\bwfh\b|home[\s-]?based|telecommut", t, re.I):
            return t
        if not t:
            return "Remote"
        # only where the role is then clearly open to India: "Yerevan, Armenia", "Russia; Moscow", "Manila" flagged remote
        # are remote INSIDE that country (19:20 the same day: 7 such rows reached the queue as "unknown")
        try:
            import gh_fastpath as _g
            if _g.india_open_role(f"{t} (Remote)", "") is not True:
                return t
        except Exception:
            return t
        return f"{t} (Remote)"

    def _fetch_ashby(self, org):
        try:
            r = requests.get(f"https://api.ashbyhq.com/posting-api/job-board/{org}",
                             timeout=30, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 200:
                return []
            jobs = r.json().get("jobs", [])
        except Exception:
            return []
        out = []
        for j in jobs:
            title = j.get("title", "")
            # every listed location (Bengaluru is often a SECONDARY one: Wonderful FDE, Falconfield) and the
            # structured remote flag (workplaceType)
            locs = [j.get("location") or ""] + [x.get("location") or "" for x in j.get("secondaryLocations") or []]
            loc = self._flag_remote("; ".join(dict.fromkeys(x for x in locs if x)),
                                    (j.get("workplaceType") or "").lower() == "remote")
            if not self._location_ok(loc, explicit_remote=bool(j.get("isRemote"))) or not _RELEVANCE_RE.search(title):
                continue
            out.append(self._api_record("ashby", j.get("id") or j.get("jobUrl"), title, org,
                       j.get("jobUrl"), j.get("descriptionPlain") or j.get("description", ""),
                       loc, j.get("publishedAt")))
        return out

    def _fetch_workable(self, account):
        """One tracked Workable account: the widget feed (title / shortcode / country / remote) — the v3 jobs list
        blocks bursts for a DAY — then the v2 job for the description, only for roles that pass the cheap checks.
        Requests are paced and sequential (see workable_jobs.py); a 429 stops this source for the run."""
        import workable_jobs as wj
        if getattr(self, "_workable_blocked", False):
            return []
        try:
            jobs = wj.widget_jobs(account)
        except (wj.RateLimited, requests.RequestException) as e:
            self._workable_blocked = isinstance(e, wj.RateLimited)
            print(f"    ! workable:{account}: {e}")
            return []
        out = []
        for j in jobs:
            title = j.get("title", "")
            remote = bool(j.get("telecommuting"))
            import gh_fastpath as _g
            loc_text = _g.workable_location(j)       # every listed location (India is often not the first)
            loc_text = ((loc_text + ", Remote") if remote else loc_text).strip(", ")
            if not self._location_ok(loc_text, explicit_remote=remote) or not _RELEVANCE_RE.search(title):
                continue
            if self.india_only:
                import gh_fastpath as _g
                if _g.india_open_role(loc_text, title) is False:
                    continue          # no description request for a role we would pause anyway
            sc = j.get("shortcode")
            desc = ""
            try:
                d = wj._get(f"https://apply.workable.com/api/v2/accounts/{account}/jobs/{sc}").json()
                desc = re.sub(r"<[^>]+>", " ", f"{d.get('description') or ''} {d.get('requirements') or ''}")
            except wj.RateLimited as e:
                self._workable_blocked = True
                print(f"    ! workable:{account}: {e}")
                break
            except Exception:
                pass
            out.append(self._api_record("workable", sc, title, wj.account_name(account) or account,
                                        f"https://apply.workable.com/{account}/j/{sc}/", desc, loc_text, j.get("published_on")))
        return out

    def _fetch_smartrecruiters(self, token):
        try:
            r = requests.get(f"https://api.smartrecruiters.com/v1/companies/{token}/postings",
                             params={"limit": 100}, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 200:
                return []
            body = r.json()
            postings = body.get("content", [])
            # limit=100 is the FIRST 100 postings. On the 10 boards with more (Renesas 602, Western Digital
            # 355, Wise 386, Arista 227, Lumenstack 422 ...) 160 of 234 India postings sat past it (95 with relevant titles).
            # Those boards are asked again for India only (country=in, up to 300), merged by id.
            if (body.get("totalFound") or 0) > len(postings):
                seen = {p_.get("id") for p_ in postings}
                try:                                   # a failure here keeps the first 100
                    for off in (0, 100, 200):
                        time.sleep(0.5)
                        ri = requests.get(f"https://api.smartrecruiters.com/v1/companies/{token}/postings",
                                          params={"limit": 100, "offset": off, "country": "in"}, timeout=30,
                                          headers={"User-Agent": "Mozilla/5.0"})
                        if ri.status_code != 200:
                            break
                        bi = ri.json()
                        new = [p_ for p_ in bi.get("content", []) if p_.get("id") not in seen]
                        seen |= {p_.get("id") for p_ in new}
                        postings += new
                        if off + 100 >= (bi.get("totalFound") or 0):
                            break
                except Exception:
                    pass
        except Exception:
            return []
        out = []
        for j in postings:
            loc = j.get("location", {}) or {}
            title = j.get("name", "")
            if not self._location_ok(loc.get("fullLocation"), explicit_remote=bool(loc.get("remote"))) or not _RELEVANCE_RE.search(title):
                continue
            # No JD in the list endpoint: the one-line stub, then the posting's own text when the title rule takes it
            desc = (f"{title}. Function: {j.get('function', {}).get('label', '')}. "
                    f"Experience level: {j.get('experienceLevel', {}).get('label', '')}. "
                    f"Location: {loc.get('fullLocation', '')}.")
            if _apply_title_ok(title):
                full = sr_description(token, str(j.get("id")))
                if full:
                    desc = f"{desc}\n\n{full}"
            url = f"https://jobs.smartrecruiters.com/{token}/{j.get('id')}"
            # the employer's own name ("NTT DATA"), not the page id ("nttdata"): the skip list and the per-company
            # cap match names
            co = ((j.get("company") or {}).get("name") or token).strip() or token
            out.append(self._api_record("smartrecruiters", j.get("id"), title, co,
                       url, desc, loc.get("fullLocation", "Remote"), j.get("releasedDate")))
        return out

    def _fetch_recruitee(self, token):
        try:
            r = requests.get(f"https://{token}.recruitee.com/api/offers/", timeout=30,
                             headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 200:
                return []
            offers = r.json().get("offers", [])
        except Exception:
            return []
        out = []
        for j in offers:
            title = str(j.get("position") or "")     # Bitfinex lists an offer whose position is a number
            if not self._location_ok(j.get("location"), explicit_remote=bool(j.get("remote"))) or not _RELEVANCE_RE.search(title):
                continue
            desc = j.get("description") or f"{title}. {j.get('department', '')}. {j.get('location', '')}"
            # the <token>.recruitee.com address, never careers_url (a custom domain the fast path cannot parse)
            url = f"https://{token}.recruitee.com/o/{j['slug']}" if j.get("slug") else j.get("careers_url")
            out.append(self._api_record("recruitee", j.get("id"), title, j.get("company_name") or token,
                       url, desc, j.get("location") or "Remote", j.get("published_at") or j.get("created_at")))
        return out

    def _fetch_bamboohr(self, token):
        """BambooHR careers board: /careers/list (locationType "1" = remote), then each relevant opening's
        /careers/<id>/detail for its description (the fit filter reads it)."""
        H = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
        try:
            r = requests.get(f"https://{token}.bamboohr.com/careers/list", timeout=30, headers=H)
            if r.status_code != 200:
                return []
            jobs = r.json().get("result") or []
        except Exception:
            return []
        out = []
        for j in jobs:
            title = j.get("jobOpeningName", "")
            al, lo = j.get("atsLocation") or {}, j.get("location") or {}
            place = ", ".join(p for p in (al.get("city") or lo.get("city"), al.get("state") or lo.get("state"),
                                          al.get("country")) if p)
            loc = place + (", Remote" if str(j.get("locationType")) == "1" else "")
            if not self._location_ok(loc) or not _RELEVANCE_RE.search(title):
                continue
            try:
                d = requests.get(f"https://{token}.bamboohr.com/careers/{j['id']}/detail", timeout=30, headers=H)
                desc = re.sub(r"<[^>]+>", " ", ((d.json().get("result") or {}).get("jobOpening") or {}).get("description") or "")
            except Exception:
                desc = title
            out.append(self._api_record("bamboohr", f"{token}-{j['id']}", title, token,
                                        f"https://{token}.bamboohr.com/careers/{j['id']}", desc, loc or "Remote", None))
        return out

    def _fetch_breezy(self, token):
        try:
            r = requests.get(f"https://{token}.breezy.hr/json", timeout=30,
                             headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 200 or not isinstance(r.json(), list):
                return []
            jobs = r.json()
        except Exception:
            return []
        out = []
        for j in jobs:
            title = j.get("name", "")
            loc = j.get("location", {}) or {}
            is_rem = bool((loc.get("is_remote")) or (loc.get("remote_details") or {}).get("value") == "remote")
            loc_text = loc.get("name") or loc.get("city") or ""
            if not self._location_ok(loc_text, explicit_remote=is_rem) or not _RELEVANCE_RE.search(title):
                continue
            desc = f"{title}. {j.get('department', '')}. {loc_text}."
            out.append(self._api_record("breezy", j.get("id") or j.get("friendly_id"), title, token,
                       j.get("url"), desc, "Remote" if is_rem or not loc_text else loc_text, j.get("published_date")))   # office roles keep their city 
        return out

    def _fetch_ats_source(self, source):
        fn = {"greenhouse": self._fetch_greenhouse, "lever": self._fetch_lever,
              "ashby": self._fetch_ashby, "smartrecruiters": self._fetch_smartrecruiters,
              "workable": self._fetch_workable,
              "recruitee": self._fetch_recruitee, "breezy": self._fetch_breezy,
              "bamboohr": self._fetch_bamboohr}[source]
        tokens = self.ats_companies.get(source, [])
        out, hits, tick = [], {}, ev.Throttle(2.0)

        def one(t):
            """One company's board. Its own error stays its own: on a single Recruitee listing with a
            numeric title raised out of ex.map and the whole source (45 boards) returned nothing."""
            try:
                return t, fn(t)
            except Exception as e:
                print(f"    ! {source}:{t} failed: {type(e).__name__}: {str(e)[:120]}")
                return t, []
        # Fetch company boards in parallel (HTTP I/O bound) — ~10x faster than serial.
        # Workable answers parallel bursts with a day-long 429: its boards go one at a time
        with ThreadPoolExecutor(max_workers=1 if source == "workable" else self.ats_workers) as ex:
            for i, (token, rows) in enumerate(ex.map(one, tokens), 1):
                if rows:
                    print(f"    {source}:{token} -> {len(rows)} remote eng roles")
                    hits[token] = len(rows)
                out.extend(rows)
                tick("boards_progress", source=source, done=i, total=len(tokens), roles=len(out))
        ev.emit("boards", source=source, companies=len(tokens), roles=len(out), hits=hits)
        if source == "smartrecruiters":
            try:
                sr_save()
                print(f"    smartrecruiters: {_sr_fetched} posting text(s) fetched, {len(_sr_cache or {})} cached")
            except Exception as e:
                print(f"    ! smartrecruiters posting-text cache not saved: {type(e).__name__}")
        return out

    def collect(self):
        all_rows = []
        jobspy_sources = [s for s in self.sources if s in JOBSPY_SOURCES]
        api_sources = [s for s in self.sources if s in API_SOURCES]
        if "remote" not in prefs.modes(self.params):   # these boards list remote roles only
            skipped = [s for s in api_sources if s in REMOTE_ONLY_SOURCES]
            api_sources = [s for s in api_sources if s not in REMOTE_ONLY_SOURCES]
            if skipped:
                print(f"[collect] skipping remote-only sources for an on-site search: {', '.join(skipped)}")
        ats_sources = [s for s in self.sources if s in ATS_SOURCES]
        hn = "hn_hiring" in self.sources and "remote" in prefs.modes(self.params)    # remote posts: remote setups only
        ev.emit("find_plan", searches=len(self.positions) * len(self.locations) * len(jobspy_sources),
                sites=jobspy_sources, positions=list(self.positions), locations=list(self.locations),
                api=api_sources + (["hn_hiring"] if hn else []),
                ats={s: len(self.ats_companies.get(s, []) or []) for s in ats_sources},
                skipped_remote_only=[s for s in self.sources if s in REMOTE_ONLY_SOURCES and s not in api_sources
                                     and s in API_SOURCES])

        # JobSpy boards: per (position x location x source). Remote-only.
        for term in self.positions:
            for location in self.locations:
                for source in jobspy_sources:
                    print(f"[collect] {source}: '{term}' in '{location}' ...")
                    try:
                        df = self._scrape_one(source, term, location)
                    except Exception as e:
                        print(f"  ! {source} scrape failed: {type(e).__name__}: {e}")
                        ev.emit("search", source=source, term=term, location=location, results=0,
                                error=f"{type(e).__name__}: {str(e)[:300]}")
                        continue
                    ev.emit("search", source=source, term=term, location=location,
                            results=0 if df is None else len(df),
                            sample=[] if df is None or len(df) == 0 else
                            [{"title": self._val(r, "title"), "company": self._val(r, "company"),
                              "location": self._val(r, "location")} for _, r in df.head(60).iterrows()])
                    if df is None or len(df) == 0:
                        print("  -> 0 results")
                        continue
                    print(f"  -> {len(df)} raw results")
                    for _, row in df.iterrows():
                        all_rows.append((source, term, location, row))
                    time.sleep(random.uniform(1.0, 2.5))  # polite jitter

        # Remote-only API boards: queried once per run (they're global remote feeds).
        for source in api_sources:
            print(f"[collect] {source} (remote API) ...")
            try:
                rows = self._fetch_api_source(source)
            except Exception as e:
                print(f"  ! {source} API failed: {type(e).__name__}: {e}")
                ev.emit("search", source=source, term="(feed)", location="", results=0,
                        error=f"{type(e).__name__}: {str(e)[:300]}")
                continue
            print(f"  -> {len(rows)} rows")
            ev.emit("search", source=source, term="(feed)", location="", results=len(rows),
                    sample=[{"title": d.get("title"), "company": d.get("company"), "location": d.get("location")}
                            for d in rows[:60]])
            for d in rows:
                all_rows.append((source, "api", "Remote", d))

        # Hacker News "Who is hiring?": companies, not postings (their boards are scanned below)
        found_links = []
        if hn:
            print("[collect] hn_hiring (Hacker News: Who is hiring?) ...")
            try:
                found_links, posts, titles = self._fetch_hn_hiring()
                print(f"  -> {posts} remote posts in {titles}, {len(found_links)} links")
                ev.emit("search", source="hn_hiring", term="(feed)", location="", results=posts,
                        sample=[{"title": t, "company": "", "location": ""} for t in titles])
            except Exception as e:
                print(f"  ! hn_hiring failed: {type(e).__name__}: {e}")
                ev.emit("search", source="hn_hiring", term="(feed)", location="", results=0,
                        error=f"{type(e).__name__}: {str(e)[:300]}")

        # VC portfolio job boards (Lightspeed, a16z, Peak XV, Sequoia, Bessemer, Chiratae, Accel, General Catalyst):
        # companies, not postings — 113 boards the sweep did not know on 
        vc = "vc_boards" in self.sources and "remote" in prefs.modes(self.params)
        if vc:
            print("[collect] vc_boards (VC portfolio job boards) ...")
            try:
                import vc_boards
                vc_links = vc_boards.employer_links(log=print)
                found_links += vc_links
                ev.emit("search", source="vc_boards", term="(feed)", location="", results=len(vc_links))
            except Exception as e:
                print(f"  ! vc_boards failed: {type(e).__name__}: {e}")
                ev.emit("search", source="vc_boards", term="(feed)", location="", results=0,
                        error=f"{type(e).__name__}: {str(e)[:300]}")

        # discovery: boards linked from this round's postings, Hacker News and the store, scanned from THIS round on
        if ats_sources:
            links = [self._val(r, "job_url_direct") for _, _, _, r in all_rows] + found_links
            links += [j.get("external_apply_url") for j in self._load_existing_records()]
            added = self.discover_boards(links, via="+".join(x for x, on in (("hn_hiring", hn), ("vc_boards", vc)) if on)
                                         + (" + links" if hn or vc else "links"))
            if added:
                by = {}
                for plat, _ in added:
                    by[plat] = by.get(plat, 0) + 1
                print(f"[collect] discovered {len(added)} new company boards: {by}")
                ev.emit("boards_added", added=[f"{p}:{t}" for p, t in added], by_platform=by)
                ats_sources = list(dict.fromkeys(ats_sources + [p for p in by if p in self.sources]))

        # Keyless ATS company-board feeds: direct apply URLs, iterate company tokens.
        for source in ats_sources:
            n_co = len(self.ats_companies.get(source, []))
            print(f"[collect] {source} ATS feeds ({n_co} companies) ...")
            try:
                rows = self._fetch_ats_source(source)
            except Exception as e:
                print(f"  ! {source} ATS failed: {type(e).__name__}: {e}")
                ev.emit("boards", source=source, companies=n_co, roles=0, hits={}, error=f"{type(e).__name__}: {str(e)[:300]}")
                continue
            print(f"  -> {len(rows)} remote eng roles from {source}")
            for d in rows:
                all_rows.append((source, "ats", "Remote", d))

        return self._build_records(all_rows)

    def _build_records(self, all_rows):
        # Accumulate: start from the existing store and dedup against it, so each
        # run GROWS the set of valid links instead of overwriting it.
        existing = self._load_existing_records()
        records = list(existing)
        seen_urls = {r.get("external_apply_url") for r in existing if r.get("external_apply_url")}
        seen_company_title = {(str(r.get("company", "")).lower().strip(),
                               str(r.get("title", "")).lower().strip()) for r in existing}
        if existing:
            print(f"[accumulate] loaded {len(existing)} existing jobs from store (will dedup against them)")
        # Skip jobs already judged-and-REJECTED in past runs (from the audit CSV) so we never
        # pay to re-judge the same rejection — the big cost leak on repeated collections.
        rej_urls, rej_ct = self._load_rejected_keys()
        seen_urls |= rej_urls
        seen_company_title |= rej_ct
        if rej_urls or rej_ct:
            print(f"[accumulate] + reject-cache: {len(rej_urls)} URLs / {len(rej_ct)} company-title keys "
                  f"from audit -> will NOT re-judge past rejects")
        stats = {"raw": len(all_rows), "already_in_store": len(existing),
                 "no_external_url": 0, "duplicate": 0,
                 "blacklisted": 0, "title_filtered": 0, "size_filtered": 0, "not_open_to_india": 0, "ai_skipped": 0,
                 "kept": 0}

        self._prefetch_short_links([self._clean_apply_url(self._val(row, "job_url_direct")) for _s, _t, _l, row in all_rows])
        # Pass 1 (serial, cheap): dedup/blacklist/size filters -> candidate records.
        candidates = []  # (record_dict, title, company, location, term, url, description)
        for source, term, location, row in all_rows:
            external_url = self._resolve_short_link(self._clean_apply_url(self._val(row, "job_url_direct")))
            title = self._val(row, "title")
            company = self._val(row, "company")

            # LinkedIn hides the employer's form; an Indeed link that only applies ON Indeed is no form either
            if (not external_url or "linkedin.com" in str(external_url)
                    or urlsplit(str(external_url)).netloc.lower().endswith("indeed.com")):
                stats["no_external_url"] += 1
                continue

            ct_key = (str(company).lower().strip(), str(title).lower().strip())
            if external_url in seen_urls or ct_key in seen_company_title:
                stats["duplicate"] += 1
                continue

            if self._is_blacklisted(title, company):
                stats["blacklisted"] += 1
                continue

            if not _apply_title_ok(title):          # never applied to anyway: no AI check, not stored
                stats["title_filtered"] += 1
                continue

            num_employees = self._val(row, "company_num_employees")
            if not self._passes_company_size(num_employees):
                stats["size_filtered"] += 1
                continue

            if self.india_only:   # NOT cached as a reject: turning the flag off brings these back
                import gh_fastpath as _g
                if _g.india_open_role(self._val(row, "location"), title) is False:
                    stats["not_open_to_india"] += 1
                    continue

            # Reserve dedup keys now so duplicates within this run aren't queued twice.
            seen_urls.add(external_url)
            seen_company_title.add(ct_key)
            description = self._val(row, "description")
            date_posted = self._val(row, "date_posted")
            row_loc = self._val(row, "location")
            # a job-search site (Indeed) often gives only a state code ("TS, IN"): the city it was SEARCHED in is
            # the city it is in (within the search radius) — keep it, or an on-site city filter drops the role
            if (source in JOBSPY_SOURCES and location and location != "Remote" and not prefs.cities_in(row_loc or "")
                    and prefs.cities_in(location)):
                row_loc = f"{location.split(',')[0]}, {row_loc}" if row_loc else location
            rec = {
                "id": self._val(row, "id"),
                "title": title,
                "company": company,
                "location": row_loc,
                "date_posted": str(date_posted) if date_posted is not None else None,
                "is_remote": bool(self._val(row, "is_remote")) if self._val(row, "is_remote") is not None else None,
                "job_level": self._val(row, "job_level"),
                "num_employees": num_employees,
                "external_apply_url": external_url,
                "listing_url": self._val(row, "job_url"),
                "company_url": self._val(row, "company_url_direct") or self._val(row, "company_url"),
                "source": source,
                "search_term": term,
                "search_location": location,
                "description": description,
            }
            candidates.append((rec, title, company, location, term, external_url, description))

        ev.emit("filter", candidates=len(candidates), **stats,
                ai=bool(self.ai is not None and self.ai._client is not None and candidates))
        # Pass 2: AI fit judgment — parallelized across workers (OpenAI calls are I/O bound).
        if self.ai is not None and self.ai._client is not None and candidates:
            print(f"[ai] judging {len(candidates)} candidates with "
                  f"{getattr(self.ai, 'job_fit_model', '?')} x {self.ai_workers} workers ...")

            def judge(c):
                _rec, _title, _co, _loc, _term, _url, _desc = c
                try:
                    v, reason = self.ai.evaluate_job_fit(_title or "", _fit_excerpt(_desc or ""))
                except Exception as e:
                    v, reason = True, f"exception during evaluation: {e}; fail-open APPLY"
                return (c, v, reason)

            with ThreadPoolExecutor(max_workers=self.ai_workers) as ex:
                for i, (c, verdict, reason) in enumerate(ex.map(judge, candidates), 1):
                    rec, title, company, location, term, url, _desc = c
                    self._audit_ai(verdict, title, company, location, term, url,
                                   description=_desc, reason=reason)  # main thread
                    ev.emit("fit", n=i, total=len(candidates), verdict="APPLY" if verdict else "SKIP", reason=reason,
                            title=title, company=company, location=rec.get("location"), source=rec.get("source"),
                            term=term, url=url, posted=rec.get("date_posted"),
                            excerpt=_fit_excerpt(_desc or "")[:1500])
                    if verdict:
                        records.append(rec)
                        stats["kept"] += 1
                    else:
                        stats["ai_skipped"] += 1
        else:
            for c in candidates:
                records.append(c[0])
                stats["kept"] += 1

        ev.emit("find_done", stats=stats, store=len(records))
        return records, stats

    def save(self, records):
        # atomic : apply workers read this file while a collection may be saving it.
        # merge : a collection runs for 30+ minutes from a copy loaded at its start; jobs another process
        # added to the store meanwhile (a second collection, a re-judge of wrongly skipped jobs) are kept, not wiped.
        # The store only ever accumulates (nothing is pruned), so keeping on-disk extras is always safe.
        import statelock
        with statelock.held():
            try:
                with open(self.json_output_file, "r", encoding="utf-8") as f:
                    disk = json.load(f)
            except (OSError, ValueError):
                disk = []
            have = {r.get("external_apply_url") for r in records}
            extra = [r for r in disk if isinstance(r, dict) and r.get("external_apply_url")
                     and r.get("external_apply_url") not in have]
            if extra:
                records = list(records) + extra
                print(f"[collect] kept {len(extra)} job(s) another process added to the store during this run")
            tmp = f"{self.json_output_file}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(records, f, indent=2, ensure_ascii=False)
            os.replace(tmp, self.json_output_file)
        print(f"\nSaved {len(records)} external jobs -> {self.json_output_file}")


def load_config(path="config.yaml"):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def main():
    print("=" * 64)
    print("External Job Collector (logged-out — no LinkedIn account signal)")
    print("=" * 64)
    params = load_config()
    collector = ExternalJobCollector(params)
    print(f"Sources: {collector.sources} | results/search: {collector.results_wanted} | "
          f"job_type: {collector.job_type} | hours_old: {collector.hours_old}")
    print(f"AI job-fit filter: {'ON' if collector.ai and collector.ai._client else 'OFF'} | "
          f"company-size filter: {'ON' if collector.enable_company_size_filter else 'OFF'}\n")

    records, stats = collector.collect()
    collector.save(records)

    from collections import Counter
    run_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print("\n" + "=" * 64)
    print(f"COLLECT RUN SUMMARY — {run_ts}")
    print("-" * 64)
    for k, v in stats.items():
        print(f"  {k}: {v}")
    by_src = Counter(r.get("source", "?") for r in records)
    print("  store by source: " + ", ".join(f"{s}={n}" for s, n in by_src.most_common()))
    # Key on location text: the is_remote flag is unreliable for ATS feeds
    # (it defaults True even for onsite "Bengaluru, India" roles).
    def _is_remote(r):
        loc = str(r.get("location") or "").lower()
        return "remote" in loc or (not loc.strip() and bool(r.get("is_remote")))
    n_remote = sum(1 for r in records if _is_remote(r))
    print(f"  remote: {n_remote} | onsite/unspecified: {len(records) - n_remote}")
    print(f"  >> new this run (kept): {stats.get('kept', 0)} | TOTAL in store: {len(records)}")
    print(f"  AI verdict audit (per-job, with reasons) -> {collector.ai_audit_file}")
    print("=" * 64)


if __name__ == "__main__":
    main()
