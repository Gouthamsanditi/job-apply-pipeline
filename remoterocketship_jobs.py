#!/usr/bin/env python3
"""Remote Rocketship (remoterocketship.com) as a SOURCE of remote roles open to India — never as an apply channel.

Its listings can be filtered to "remote, open to India" and every opening carries the employer's own application
link (Workable / Greenhouse / Lever / Ashby / ...). Openings on a form the fast path fills are handed to the normal
pipeline, which applies on the EMPLOYER'S form with every gate; the rest have their companies staged in
remoterocketship_companies.json (for future fillers / board discovery).

Without an account a filtered page shows only its 20 newest openings (no page 2), so the source is a set of job-title
filters polled newest-first: "Software Engineer" gets ~14 new India-remote roles a day, so collecting at least daily
catches nearly all of them. Public pages only (robots.txt disallows /api, which is never called), one request every
~1.5s, openings already judged are cached in remoterocketship_seen.json and never fetched twice, and a 403/429
stops the source.
"""
import os
import re
import json
import time
import urllib.parse

import requests

import jobgether_jobs as jg      # ats_url: employer link -> URL the fast path parses

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = "https://www.remoterocketship.com"
SEEN_FILE = os.path.join(HERE, "remoterocketship_seen.json")
COMPANIES_FILE = os.path.join(HERE, "remoterocketship_companies.json")
# Title filters (their taxonomy). India + remote: Software Engineer 1141 open / 95 new a week,
# Full-stack 496/38, Backend 262/14, Solutions 125/13, AI 108/8 ... the small ones still add a few roles each.
TITLES = ["Software Engineer", "Full-stack Engineer", "AI Engineer", "Machine Learning Engineer", "Backend Engineer",
          "Forward Deployed Engineer", "Solutions Engineer", "Product Engineer", "Platform Engineer", "Data Scientist",
          "Applied Scientist", "LLM Engineer", "Generative AI Engineer", "Founding Engineer", "Full Stack Developer",
          "Python Developer", "Data Engineer"]
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0 Safari/537.36", "Accept": "text/html"}
PACE = 1.5
GHOST_MAX = 60          # their "ghost job" score (0-100): at or above, the posting is likely stale or never filled
_OPEN_LOC = {"worldwide", "anywhere", "asia", "apac", "south asia", "asia pacific", "emea"}
_NOT_FULL_TIME = re.compile(r"\b(freelance|ai trainer|part[\s-]?time|internship|intern)\b", re.I)
_INTERN = re.compile(r"\bintern(ship)?s?\b", re.I)
_GIG = re.compile(r"\b(freelance|part[\s-]?time)\b", re.I)
_AI_GIG = re.compile(r"\bai (data )?(trainer|tutor|task|evaluator|rater)|\b(llm|model|prompt) (trainer|evaluator|rater)|"
                     r"ai training|swe-?bench|coding (expert|specialist)", re.I)
NFT_RULE = "2026-12-02"     # records judged "not_full_time" under an older rule are judged again


def not_full_time(j, title, title_ok):
    """True when the role is not one the candidate takes on employment terms. CONTRACT roles are kept (the candidate's answer
    full-time contractor roles without benefits are fine; Trail "Forward Deployed Engineer - Contract" and 3Y's
    roles were dropped), and part-time / freelance AI-training gigs in technical domains are kept (the candidate's "Yes" ).
    Internships never."""
    et = str(j.get("employmentType") or "full-time").lower()
    if "intern" in et or _INTERN.search(title):
        return True
    if "part" in et or "freelance" in et or _GIG.search(title) or re.search(r"\bai trainer\b", title, re.I):
        return not (_AI_GIG.search(title) and title_ok(title))
    return not ("full" in et or "contract" in et or "temp" in et)


class Blocked(Exception):
    pass


_last = [0.0]


def _get(path):
    wait = PACE - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait)
    _last[0] = time.time()
    r = requests.get(BASE + path, headers=UA, timeout=30)
    if r.status_code in (403, 429):
        raise Blocked(f"{path} -> {r.status_code}")
    r.raise_for_status()
    return r.text


def _props(page):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    return json.loads(m.group(1))["props"]["pageProps"] if m else {}


def apply_url(url):
    """The employer link as a URL the fast path fills (Greenhouse / Lever / Ashby / Workable / Recruitee /
    BambooHR / Breezy / Jobvite / RippleHire / Keka / JazzHR / Dayforce), or None for an ATS it does not fill yet."""
    u = jg.ats_url(url or "")
    if u:
        return u
    import gh_fastpath as g
    plat, tok, jid = g.extra_ids(url or "")
    if not plat:
        return None
    return {"recruitee": f"https://{tok}.recruitee.com/o/{jid}",
            "bamboohr": f"https://{tok}.bamboohr.com/careers/{jid}"}.get(plat) or url     # the others: their own link


def _load(path, default):
    try:
        return json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return default


def listing(title):
    """The 20 newest remote openings open to India for one title filter (the site double-encodes the value)."""
    q = urllib.parse.quote(urllib.parse.quote(title))
    return _props(_get(f"/?page=1&sort=DateAdded&jobTitle={q}&locations=India")).get("initialJobOpenings") or []


def location_label(j):
    """A location string the India classifier reads correctly, or None if the opening is not open to India."""
    loc = (j.get("location") or "").strip()
    countries = [c for c in (j.get("locationCountries") or []) if c]
    if countries:
        return "Remote - " + ", ".join(countries) if "India" in countries else None
    if loc == "India":
        return "Remote - India"
    if loc.lower() in _OPEN_LOC:
        return f"Remote - {loc} (open to India)"
    return None


def description(j):
    """Full description, requirements and benefits from the opening's own page."""
    jo = _props(_get(f"/company/{j['company']['slug']}/jobs/{j['slug']}/")).get("jobOpening") or {}
    parts = [("", jo.get("roleDescription")), ("Requirements:\n", jo.get("roleRequirements")),
             ("Benefits:\n", jo.get("benefits"))]
    text = "\n\n".join(h + t for h, t in parts if t)
    return text or j.get("twoLineJobDescriptionSummary") or ""


def india_remote_roles(title_ok, max_details=150, log=print):
    """[(opening dict, apply url)] for India-open, full-time openings on a supported employer form."""
    seen = _load(SEEN_FILE, {})
    companies = _load(COMPANIES_FILE, {})
    openings = {}
    try:
        for t in TITLES:
            for j in listing(t):
                openings.setdefault(str(j["id"]), j)
    except (Blocked, requests.RequestException, ValueError, KeyError) as e:
        log(f"  ! remoterocketship listing stopped: {e}")
    # judged before as "unsupported ATS" but fillable now (a filler was added since): judge again
    fresh = [(k, j) for k, j in openings.items()
             if k not in seen or (seen[k].get("status") == "unsupported_ats" and apply_url(j.get("url")))
             or (seen[k].get("status") == "not_full_time" and seen[k].get("nft_rule") != NFT_RULE)]
    log(f"  remoterocketship: {len(openings)} openings listed, {len(fresh)} not judged before")
    details = 0
    for k, j in fresh:
        title = (j.get("roleTitle") or "").strip()
        company = ((j.get("company") or {}).get("name") or "").strip()
        url = apply_url(j.get("url"))
        loc = location_label(j)
        status = ("not_india" if not loc or j.get("locationType") != "remote"
                  else "not_full_time" if not_full_time(j, title, title_ok)
                  else "irrelevant" if not title_ok(title)
                  else "ghost" if (j.get("ghostScore") or 0) >= GHOST_MAX
                  else "kept" if url else "unsupported_ats")
        rec = {"status": status, "title": title[:120], "company": company[:80], "url": j.get("url"),
               "page": f"/company/{(j.get('company') or {}).get('slug')}/jobs/{j.get('slug')}/",
               "at": time.strftime("%Y-%m-%d"), "nft_rule": NFT_RULE}
        if status == "kept":
            if details >= max_details:       # judged again next run, when the detail budget is free
                continue
            try:
                desc = description(j)
                details += 1
            except (Blocked, requests.RequestException, ValueError, KeyError) as e:
                log(f"  ! remoterocketship details stopped after {details}: {e}")
                break
            rec.update(ats_url=url, location=loc, date=(j.get("created_at") or "")[:10], description=desc[:12000],
                       ghost=j.get("ghostScore"))
        elif status == "unsupported_ats":
            host = re.sub(r"^https?://([^/]+).*", r"\1", j.get("url") or "")
            e = companies.setdefault(company, {"host": host, "website": (j.get("company") or {}).get("homePageURL"),
                                               "roles": []})
            if title not in e["roles"]:
                e["roles"].append(title)
        seen[k] = rec
    json.dump(seen, open(SEEN_FILE, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    json.dump(companies, open(COMPANIES_FILE, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    st = {}
    for k, _ in fresh:
        s = (seen.get(k) or {}).get("status", "deferred")
        st[s] = st.get(s, 0) + 1
    log(f"  remoterocketship: judged {len(fresh)} -> {st}")
    # every kept opening, old or new: the collector de-duplicates against its store
    return [(v, v["ats_url"]) for v in seen.values() if v.get("status") == "kept" and v.get("ats_url")]


if __name__ == "__main__":
    import collect_external_jobs as cej
    for o, u in india_remote_roles(lambda t: bool(cej._RELEVANCE_RE.search(t))):
        print(f"  {o['company'][:26]:<26} | {o['title'][:55]:<55} | {o['location'][:22]:<22} | {u}")
