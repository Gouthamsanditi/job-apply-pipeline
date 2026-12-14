#!/usr/bin/env python3
"""Venture-capital portfolio job boards as a DISCOVERY source: they list jobs at their portfolio companies with a link
to the employer's own apply page (Greenhouse / Lever / Ashby / Workable), so they name companies the board sweep does
not know yet. Like Hacker News "Who is hiring?", only the LINKS are used: each new company board is checked and added
to ats_companies.json, and its roles then come through the usual sweep with the usual filters (title, remote, open to
India, AI fit).

. Remote jobs located in India on each board that day:
  Consider boards  Lightspeed 73, a16z 79, Peak XV 46, Bessemer 28, Sequoia 20, Chiratae 6
  Getro boards     Accel 86 (mostly Workday), General Catalyst 27
Not readable without a login: Elevation (401), YC Work at a Startup, Blume (gone), Nexus (dead certificate).

How each platform is read (no login, no account):
  Consider  GET https://<host>/jobs keeps the session cookie and carries "csrfToken" in window.serverInitialData;
            POST https://<host>/api-boards/search-jobs with header X-CSRF-Token, body
            {"meta": {"size": 100}, "board": {"id": <board>, "isParent": true}, "query": {...}, "grouped": false};
            the next page passes the response's meta.sequence back in meta.
  Getro     POST https://api.getro.com/api/v2/collections/<id>/search/jobs (Accept + Content-Type JSON) with
            {"hits_per_page": 100, "page": N, "filters": {"work_mode": ["remote"], "searchable_locations": [...]}}.

Requests are sequential and few (about 40 a round). Workable links are kept only from India-located remote jobs:
every Workable board added is one more request against Workable's strict rate limit each round.
"""
import re
import time

import requests

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")
CONSIDER = {                                   # host -> board id
    "jobs.lsvp.com": "lightspeed",
    "portfoliojobs.a16z.com": "andreessen-horowitz",
    "careers.peakxv.com": "sequoia-capital-india",
    "jobs.sequoiacap.com": "sequoia-capital",
    "jobs.bvp.com": "bessemer-ventures",
    "careers.chiratae.com": "chiratae",
}
GETRO = {"Accel": 8672, "General Catalyst": 222}
_ATS = re.compile(r"(boards|job-boards)\.greenhouse\.io/|jobs\.lever\.co/|jobs\.ashbyhq\.com/|apply\.workable\.com/", re.I)


def _consider(host, board, query, pages, log):
    s = requests.Session()
    s.headers["User-Agent"] = UA
    page = s.get(f"https://{host}/jobs", timeout=30)
    m = re.search(r'"csrfToken"\s*:\s*"([^"]+)"', page.text)
    if not m:
        raise RuntimeError("no csrfToken on the jobs page")
    meta, out = {"size": 100}, []
    for _ in range(pages):
        r = s.post(f"https://{host}/api-boards/search-jobs", timeout=30,
                   headers={"X-CSRF-Token": m.group(1), "Content-Type": "application/json", "Accept": "application/json"},
                   json={"meta": meta, "board": {"id": board, "isParent": True}, "query": query, "grouped": False})
        r.raise_for_status()
        d = r.json()
        jobs = d.get("jobs") or []
        out += [(j.get("applyUrl") or j.get("url") or "", j.get("locations") or []) for j in jobs]
        seq = (d.get("meta") or {}).get("sequence")
        if len(jobs) < 100 or not seq:
            break
        meta = {"size": 100, "sequence": seq}
        time.sleep(0.5)
    return out


def _getro(cid, filters, pages):
    out = []
    for p in range(pages):
        r = requests.post(f"https://api.getro.com/api/v2/collections/{cid}/search/jobs", timeout=30,
                          headers={"User-Agent": UA, "Content-Type": "application/json", "Accept": "application/json"},
                          json={"hits_per_page": 100, "page": p, "filters": filters, "query": ""})
        r.raise_for_status()
        jobs = ((r.json() or {}).get("results") or {}).get("jobs") or []
        out += [(j.get("url") or "", j.get("locations") or []) for j in jobs]
        if len(jobs) < 100:
            break
        time.sleep(0.5)
    return out


def employer_links(remote_pages=2, india_pages=3, log=print):
    """Apply links on the employers' own ATS from every board: remote jobs in India (all of them, up to india_pages
    pages) and the newest remote jobs anywhere (remote_pages pages: "Remote" postings open to India are often not
    tagged India). Workable links only from the India set. One failing board never stops the others."""
    links, counts = [], {}
    for host, board in CONSIDER.items():
        try:
            india = _consider(host, board, {"remoteOnly": True, "locations": ["India"]}, india_pages, log)
            anywhere = _consider(host, board, {"remoteOnly": True}, remote_pages, log) if remote_pages else []
        except Exception as e:
            log(f"  vc_boards {host}: {type(e).__name__}: {str(e)[:120]}")
            continue
        got = [u for u, _ in india if _ATS.search(u)] + [u for u, _ in anywhere
                                                          if _ATS.search(u) and "workable.com" not in u]
        counts[host] = (len(india), len(anywhere), len(got))
        links += got
        time.sleep(1)
    for name, cid in GETRO.items():
        try:
            india = _getro(cid, {"work_mode": ["remote"], "searchable_locations": ["India"]}, india_pages)
            anywhere = _getro(cid, {"work_mode": ["remote"]}, remote_pages) if remote_pages else []
        except Exception as e:
            log(f"  vc_boards {name}: {type(e).__name__}: {str(e)[:120]}")
            continue
        got = [u for u, _ in india if _ATS.search(u)] + [u for u, _ in anywhere
                                                          if _ATS.search(u) and "workable.com" not in u]
        counts[name] = (len(india), len(anywhere), len(got))
        links += got
        time.sleep(1)
    log("  vc_boards: " + ", ".join(f"{k.split('.')[-2] if '.' in k else k} {a}+{b}->{c}" for k, (a, b, c) in counts.items())
        + "  (India-remote + newest remote -> links to a supported job board)")
    return links


if __name__ == "__main__":
    import sys
    sys.path.insert(0, ".")
    import collect_external_jobs as cej
    ls = employer_links()
    boards = {cej.board_of(u) for u in ls} - {None}
    print(len(ls), "links,", len(boards), "distinct company boards")
