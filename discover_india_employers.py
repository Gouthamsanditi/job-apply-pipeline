#!/usr/bin/env python3
"""Find employers that hire REMOTE-from-India for the candidate's target roles, and the ATS board each one
posts on (Greenhouse / Lever / Ashby; Workable is covered by workable_jobs.py) — so the regular collector (which only sweeps known boards) starts covering them.

WHY: with onlyRolesOpenToIndia on, only ~9% of what the board sweep kept was open to India :
the tracked boards are mostly US companies. Himalayas tags every remote job with the countries allowed to
apply, so it is a good DISCOVERY source of India-eligible employers. Its job pages hide the employer's apply
link, so jobs are not taken from it directly — instead each company's own Greenhouse / Lever / Ashby /
Workable board is located and verified, and the collector then pulls full descriptions + real apply URLs.

Nothing is merged into ats_companies.json here: results are STAGED for review in ats_companies_india.json.

    python discover_india_employers.py              # discover + stage
    python discover_india_employers.py --merge      # merge the staged boards into ats_companies.json
"""
import os
import re
import sys
import json
import time
import argparse
from concurrent.futures import ThreadPoolExecutor

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
STAGED = os.path.join(HERE, "ats_companies_india.json")
ATS_FILE = os.path.join(HERE, "ats_companies.json")
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0 Safari/537.36", "Accept": "application/json"}
TERMS = ["software engineer", "machine learning engineer", "ai engineer", "llm engineer", "data scientist",
         "backend engineer", "full stack engineer", "applied scientist", "computer vision engineer",
         "platform engineer", "data engineer", "generative ai"]
RELEVANT = re.compile(r"engineer|developer|scientist|machine learning|\bml\b|\bai\b|data|llm|backend|full ?stack|"
                      r"platform|infrastructure|software", re.I)


def himalayas_companies(pages=5):
    """{slug: {"name", "roles"}} for companies with India-eligible remote roles matching the target terms."""
    found = {}
    for term in TERMS:
        for page in range(pages):
            try:
                r = requests.get("https://himalayas.app/jobs/api/search", headers=UA, timeout=25,
                                 params={"q": term, "country": "India", "limit": 20, "offset": page * 20})
                jobs = (r.json().get("jobs") or []) if r.status_code == 200 else []
            except Exception:
                jobs = []
            if not jobs:
                break
            for j in jobs:
                restr = j.get("locationRestrictions") or []
                if restr and "India" not in restr:            # India-eligible: worldwide ([]) or India listed
                    continue
                if not RELEVANT.search(j.get("title") or ""):
                    continue
                e = found.setdefault(j.get("companySlug") or "", {"name": j.get("companyName") or "", "roles": 0})
                e["roles"] += 1
            time.sleep(0.4)                                    # polite to a free API
    found.pop("", None)
    return found


def slug_variants(slug, name):
    base = {slug, slug.replace("-", "")}
    n = (name or "").lower()
    n = re.sub(r"[.,&']", " ", n)
    n = re.sub(r"\b(inc|incorporated|ltd|limited|llc|gmbh|corp|corporation|co|technologies|technology|labs|hq|"
               r"software|the)\b", " ", n)
    words = [w for w in re.split(r"\s+", n) if w]
    if words:
        base |= {"".join(words), "-".join(words), words[0]}
    return [b for b in base if b and len(b) >= 3]


def probe(slug):
    hits = []
    try:
        r = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", timeout=12, headers=UA)
        if r.status_code == 200 and r.json().get("jobs"):
            hits.append(("greenhouse", slug, len(r.json()["jobs"])))
    except Exception:
        pass
    try:
        r = requests.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}, timeout=12, headers=UA)
        if r.status_code == 200 and isinstance(r.json(), list) and r.json():
            hits.append(("lever", slug, len(r.json())))
    except Exception:
        pass
    try:
        r = requests.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=12, headers=UA)
        if r.status_code == 200 and r.json().get("jobs"):
            hits.append(("ashby", slug, len(r.json()["jobs"])))
    except Exception:
        pass
    # NOT Workable: probing ~280 slugs in parallel there earned a day-long 429 . Workable roles come
    # from its own remote+India search instead (workable_jobs.py, collector source "workable_search").
    return hits


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--merge", action="store_true", help="merge the staged boards into ats_companies.json")
    ap.add_argument("--pages", type=int, default=5)
    args = ap.parse_args()

    if args.merge:
        staged = json.load(open(STAGED))
        ats = json.load(open(ATS_FILE))
        added = 0
        for ats_name, slugs in staged.get("boards", {}).items():
            cur = ats.setdefault(ats_name, [])
            for s_ in slugs:
                if s_ not in cur:
                    cur.append(s_); added += 1
        json.dump(ats, open(ATS_FILE, "w"), indent=1)
        print(f"merged {added} new boards into {ATS_FILE}")
        return

    cos = himalayas_companies(args.pages)
    print(f"[himalayas] {len(cos)} companies with India-eligible remote roles for the target titles")
    ats = json.load(open(ATS_FILE))
    known = {s_ for v in ats.values() if isinstance(v, list) for s_ in v}
    cands = sorted({v for slug, e in cos.items() for v in slug_variants(slug, e["name"])} - known)
    print(f"[probe] {len(cands)} candidate slugs not already tracked x 4 platforms ...")
    with ThreadPoolExecutor(max_workers=12) as ex:
        results = [h for hs in ex.map(probe, cands) for h in hs]
    boards = {}
    for ats_name, slug, n in results:
        boards.setdefault(ats_name, []).append(slug)
    staged = {"generated": time.strftime("%Y-%m-%d %H:%M"), "source": "himalayas country=India",
              "boards": {k: sorted(set(v)) for k, v in boards.items()},
              "companies": {k: v for k, v in cos.items()}}
    json.dump(staged, open(STAGED, "w"), indent=1)
    print(f"[staged] {sum(len(v) for v in staged['boards'].values())} new boards -> {STAGED}: "
          + ", ".join(f"{k} {len(v)}" for k, v in staged["boards"].items()))


if __name__ == "__main__":
    main()
