#!/usr/bin/env python3
"""Jobgether (jobgether.com) as a SOURCE of remote roles open to India — never as an apply channel.

Jobgether re-lists remote jobs with each employer's list of countries allowed to apply (schema.org JobPosting
`applicantLocationRequirements`) and, for some offers, the employer's own application link (Greenhouse / Lever /
Ashby / Workable). Those offers are handed to the normal pipeline, which applies on the EMPLOYER'S form with every
gate. Offers that can only be applied to through a Jobgether sign-in are not applied to; their companies are
staged in jobgether_companies.json so their own job boards can be looked up (discover_india_employers.py).

Its "India" listings are not strict (a Cedarpeak role listed there accepts US applicants only), so eligibility
comes from the offer's own country list. Public pages only (robots.txt allows them), one request every ~1.3s,
offers already checked are cached in jobgether_seen.json and never fetched twice, and a 403/429 stops the source.
"""
import os
import re
import json
import html
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = "https://jobgether.com"
SEEN_FILE = os.path.join(HERE, "jobgether_seen.json")
COMPANIES_FILE = os.path.join(HERE, "jobgether_companies.json")
LISTINGS = ["/remote-jobs/india/software-engineer", "/remote-jobs/india/full-stack-engineer"]
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0 Safari/537.36", "Accept": "text/html"}
PACE = 1.3
# A country list with India AND other non-US countries is a real "open to India" list. Jobgether also mixes US
# STATE codes into the same field, where "IN" means Indiana — a US-states-only list is never India.
_NON_US = {"PK", "BD", "LK", "NP", "SG", "MY", "PH", "ID", "TH", "VN", "AE", "GB", "DE", "FR", "NL", "PL", "ES", "PT",
           "AU", "JP", "KR", "BR", "MX", "AR", "ZA", "NG", "KE", "EG", "TR", "IL", "IE", "IT", "SE", "CH", "AT", "BE"}
_ATS = re.compile(r"https?://(?:boards|job-boards)\.greenhouse\.io/(?:embed/job_app\?for=([a-z0-9_-]+)(?:&|&#38;|&amp;)token=(\d+)"
                  r"|([a-z0-9_-]+)/jobs/(\d+))"
                  r"|https?://jobs\.lever\.co/([a-z0-9_.-]+)/([0-9a-f-]{36})"
                  r"|https?://jobs\.ashbyhq\.com/([^/\"'\s?#]+)/([0-9a-f-]{36})"
                  r"|https?://apply\.workable\.com/([a-z0-9-]+)/j/([0-9A-Z]{10})", re.I)


class Blocked(Exception):
    pass


_last = [0.0]


def _get(url):
    wait = PACE - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait)
    _last[0] = time.time()
    r = requests.get(url, headers=UA, timeout=30)
    if r.status_code in (403, 429):
        raise Blocked(f"{url} -> {r.status_code}")
    return r


def _load(path, default):
    try:
        return json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return default


def ats_url(page):
    """The employer's own application link in an offer page, as a URL the fast path parses — or None."""
    m = _ATS.search(page)
    if not m:
        return None
    g = m.groups()
    if g[0] or g[2]:
        return f"https://job-boards.greenhouse.io/{(g[0] or g[2]).lower()}/jobs/{g[1] or g[3]}"
    if g[4]:
        return f"https://jobs.lever.co/{g[4]}/{g[5]}"
    if g[6]:
        return f"https://jobs.ashbyhq.com/{g[6]}/{g[7]}"
    return f"https://apply.workable.com/{g[8]}/j/{g[9]}/"


def india_eligible(codes):
    return "IN" in codes and (len(codes) == 1 or bool(codes & _NON_US))


def offer(path):
    """The offer's JobPosting fields plus the employer's link (None if it has to be applied to via Jobgether)."""
    page = _get(BASE + path).text
    jp = None
    for blk in re.findall(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", page, re.S):
        try:
            d = json.loads(blk)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("@type") == "JobPosting":
            jp = d
    if not jp:
        return None
    codes = {c.get("name") for c in (jp.get("applicantLocationRequirements") or []) if isinstance(c, dict)}
    org = jp.get("hiringOrganization") or {}
    return {"title": html.unescape(jp.get("title") or "").strip(), "company": html.unescape(org.get("name") or "").strip(),
            "website": org.get("sameAs") or "", "codes": sorted(c for c in codes if c), "india": india_eligible(codes),
            "only_india": codes == {"IN"}, "description": html.unescape(jp.get("description") or ""),
            "date": (jp.get("datePosted") or "")[:10], "ats_url": ats_url(page)}


def india_remote_roles(title_ok, max_pages=6, max_offers=250, log=print):
    """[(offer dict, apply url)] for India-eligible offers with the employer's own form link and a relevant title."""
    seen = _load(SEEN_FILE, {})
    companies = _load(COMPANIES_FILE, {})
    paths = []
    try:
        for base in LISTINGS:
            for n in range(1, max_pages + 1):
                r = _get(BASE + base + ("" if n == 1 else f"/{n}"))
                if r.status_code != 200:
                    break
                found = re.findall(r'href="(/offer/[0-9a-f]{24}-[^"]+)"', r.text)
                if not found:
                    break
                paths += found
    except (Blocked, requests.RequestException) as e:
        log(f"  ! jobgether listing stopped: {e}")
    paths = list(dict.fromkeys(paths))
    # the offer slug carries the title: skip obvious non-engineering roles before fetching anything
    fresh = [p for p in paths if p not in seen and title_ok(p.split("-", 1)[1].replace("-", " "))]
    log(f"  jobgether: {len(paths)} offers listed, {len(fresh)} new with a relevant-looking title")
    out, fetched = [], 0
    for p in fresh[:max_offers]:
        try:
            o = offer(p)
            fetched += 1
        except (Blocked, requests.RequestException) as e:
            log(f"  ! jobgether offers stopped after {fetched}: {e}")
            break
        if not o:
            seen[p] = {"status": "unreadable"}
            continue
        rel = title_ok(o["title"])
        import gh_fastpath as _g        # a country in the TITLE wins ("Senior Software Engineer, Devices - Türkiye")
        india = o["india"] and _g.india_open(o["title"]) is not False
        status = ("not_india" if not india else "irrelevant" if not rel else "kept" if o["ats_url"] else "jobgether_only")
        seen[p] = {"status": status, "title": o["title"][:120], "company": o["company"][:80], "ats_url": o["ats_url"],
                   "at": time.strftime("%Y-%m-%d")}
        if status == "kept":             # everything the collector needs, so a later run can hand it over again
            seen[p].update(description=o["description"][:12000], date=o["date"], only_india=o["only_india"])
        elif status == "jobgether_only":     # its own board may list the same role: stage it for discovery
            e = companies.setdefault(o["company"], {"website": o["website"], "roles": []})
            if o["title"] not in e["roles"]:
                e["roles"].append(o["title"])
    json.dump(seen, open(SEEN_FILE, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    json.dump(companies, open(COMPANIES_FILE, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    # every kept offer, old or new: the collector de-duplicates against its store, so handing them over again is free
    out = [({"title": v["title"], "company": v["company"], "description": v.get("description", ""), "date": v.get("date", ""),
             "only_india": v.get("only_india", False), "offer": p}, v["ats_url"])
           for p, v in seen.items() if v.get("status") == "kept" and v.get("ats_url")]
    st = {}
    for p in fresh[:max_offers]:
        k = (seen.get(p) or {}).get("status", "skipped")
        st[k] = st.get(k, 0) + 1
    log(f"  jobgether: fetched {fetched} offers -> {st}")
    return out


if __name__ == "__main__":
    import collect_external_jobs as cej
    for o, u in india_remote_roles(lambda t: bool(cej._RELEVANCE_RE.search(t))):
        print(f"  {o['company'][:26]:<26} | {o['title'][:55]:<55} | {u}")
