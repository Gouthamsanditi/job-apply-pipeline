#!/usr/bin/env python3
"""Discover which ATS (Greenhouse / Lever / Ashby) a company uses, and auto-grow
ats_companies.json with verified tokens.

Throw a big list of candidate company slugs at it; it probes all three keyless
ATS APIs in parallel and keeps only the ones that actually return a job board.
This is how the company list scales to hundreds (-> 1000s of jobs) without
hand-verifying each token.

Usage:
  python discover_ats_tokens.py                 # probe the built-in seed list
  python discover_ats_tokens.py names.txt       # probe slugs from a file (one per line)
  python discover_ats_tokens.py --dry            # probe but DON'T write the file
"""
import sys
import json
import os
from concurrent.futures import ThreadPoolExecutor

import requests

H = {"User-Agent": "Mozilla/5.0"}
ATS_FILE = "ats_companies.json"

# Generous candidate slugs (tech / AI / startups). Unverified — the prober keeps
# only the ones that actually resolve. Add freely; wrong guesses are just dropped.
SEED = """
anthropic databricks stripe figma airtable brex gusto instacart coinbase dropbox
reddit pinterest doordash cloudflare datadog samsara ramp plaid gitlab elastic
hashicorp twilio robinhood scaleai notion discord lyft asana benchling retool vanta
rippling mixpanel amplitude sourcegraph temporalio render fivetran dbtlabs webflow
grammarly chime affirm faire gemhq calendly miro snowflake confluent mongodb gitpod
weightsandbiases huggingface runwayml adept harvey glean sierra writer abridge cresta
tome openai mistral perplexity cohere vercel replit modal baseten together fireworks
openpipe hebbia character scale elevenlabs suno decagon mercor clay deel instabase
lambdalabs aledade workwave kobie netflix spotify palantir match voleon attentive nuro
upstart kajabi veeva gocardless showpad yelp thumbtack anyscale wandb pinecone weaviate
langchain llamaindex chroma cohereai assemblyai deepgram replicate banana groq cerebras
sambanova together-ai contextual reka inflection adept-ai imbue magic poolside cursor
codeium tabnine sourcegraph-2 warp arc descript loom notion-2 linear coda airtable-2
clickup monday smartsheet zapier make tray workato segment rudderstack hightouch census
hex deepnote mode metabase preset lightdash atlan montecarlo bigeye soda greatexpectations
""".split()


def probe_greenhouse(slug):
    try:
        r = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", timeout=15, headers=H)
        if r.status_code == 200 and r.json().get("jobs"):
            return ("greenhouse", slug, len(r.json()["jobs"]))
    except Exception:
        pass
    return None


def probe_lever(slug):
    try:
        r = requests.get(f"https://api.lever.co/v0/postings/{slug}?mode=json", timeout=15, headers=H)
        if r.status_code == 200 and isinstance(r.json(), list) and r.json():
            return ("lever", slug, len(r.json()))
    except Exception:
        pass
    return None


def probe_ashby(slug):
    try:
        r = requests.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=15, headers=H)
        if r.status_code == 200 and r.json().get("jobs"):
            return ("ashby", slug, len(r.json()["jobs"]))
    except Exception:
        pass
    return None


def probe_smartrecruiters(slug):
    try:
        r = requests.get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=1", timeout=15, headers=H)
        if r.status_code == 200 and r.json().get("totalFound"):
            return ("smartrecruiters", slug, r.json()["totalFound"])
    except Exception:
        pass
    return None


def probe_recruitee(slug):
    try:
        r = requests.get(f"https://{slug}.recruitee.com/api/offers/", timeout=15, headers=H)
        if r.status_code == 200 and r.json().get("offers"):
            return ("recruitee", slug, len(r.json()["offers"]))
    except Exception:
        pass
    return None


def probe_breezy(slug):
    try:
        r = requests.get(f"https://{slug}.breezy.hr/json", timeout=15, headers=H)
        if r.status_code == 200 and isinstance(r.json(), list) and r.json():
            return ("breezy", slug, len(r.json()))
    except Exception:
        pass
    return None


PROBES = {"g": probe_greenhouse, "l": probe_lever, "a": probe_ashby,
          "s": probe_smartrecruiters, "r": probe_recruitee, "b": probe_breezy}
ATS_KEYS = ["greenhouse", "lever", "ashby", "smartrecruiters", "recruitee", "breezy"]


def discover(slugs):
    tasks = [(code, s) for s in slugs for code in PROBES]
    hits = {k: {} for k in ATS_KEYS}
    with ThreadPoolExecutor(max_workers=24) as ex:
        for res in ex.map(lambda t: PROBES[t[0]](t[1]), tasks):
            if res:
                ats, slug, n = res
                if slug not in hits[ats] or n > hits[ats][slug]:
                    hits[ats][slug] = n
    return hits


def merge_into_file(hits):
    existing = {k: [] for k in ATS_KEYS}
    comment = "Company tokens for keyless ATS discovery. Auto-grown by discover_ats_tokens.py. Invalid tokens are skipped at collection time."
    if os.path.exists(ATS_FILE):
        try:
            data = json.load(open(ATS_FILE, encoding="utf-8"))
            comment = data.get("_comment", comment)
            for k in existing:
                existing[k] = [t for t in data.get(k, []) if isinstance(t, str)]
        except Exception:
            pass
    out = {"_comment": comment}
    added = {}
    for ats in existing:
        merged = list(dict.fromkeys(existing[ats] + sorted(hits[ats].keys())))
        added[ats] = len(merged) - len(existing[ats])
        out[ats] = merged
    json.dump(out, open(ATS_FILE, "w", encoding="utf-8"), indent=2)
    return added, out


def _slugify(name):
    import re
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _read_candidates(path):
    """Read candidate slugs from a .txt (one per line) or .csv (first/Company column).
    Company names are slugified; bare slugs pass through."""
    rows = [l.rstrip("\n") for l in open(path, encoding="utf-8") if l.strip()]
    if path.lower().endswith(".csv"):
        out = []
        header = rows[0].split(",")
        ci = header.index("Company") if "Company" in header else 0
        for line in rows[1:]:
            cell = line.split(",")[ci].strip().strip('"')
            if cell:
                out.append(_slugify(cell))
        return out
    return [s.strip() for s in rows]


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    dry = "--dry" in sys.argv
    if args and os.path.exists(args[0]):
        slugs = _read_candidates(args[0])
    else:
        slugs = SEED
    slugs = list(dict.fromkeys(s.lower() for s in slugs if s))
    print(f"Probing {len(slugs)} candidate slugs x {len(PROBES)} ATSes = {len(slugs)*len(PROBES)} checks ...")
    hits = discover(slugs)
    for ats in ATS_KEYS:
        toks = sorted(hits[ats].items(), key=lambda x: -x[1])
        print(f"\n{ats}: {len(toks)} verified boards")
        for slug, n in toks[:10]:
            print(f"  {slug:24} {n} jobs")
        if len(toks) > 10:
            print(f"  ... +{len(toks)-10} more")
    total = sum(len(hits[a]) for a in hits)
    print(f"\nTotal verified boards: {total}")
    if dry:
        print("(--dry: not writing ats_companies.json)")
        return
    added, out = merge_into_file(hits)
    print(f"Merged into {ATS_FILE}: +{added} new | now "
          f"{ {a: len(out[a]) for a in ATS_KEYS} }")


if __name__ == "__main__":
    main()
