#!/usr/bin/env python3
"""Find company job boards on Greenhouse (incl. EU) / Ashby / Lever / Breezy / Recruitee that we do not scan yet, from Common Crawl's public URL index,
and add the ones with roles the candidate would apply to (or any India / Bangalore / Hyderabad role) to ats_companies.json.

Why : the round's collection looked at 18,965 postings and kept 15 new ones: every board on the list had
been seen. The first run of this found 4,326 unknown boards in one snapshot; 432 passed the screen and one collection
over them kept 202 new jobs.

How:
  1. Slugs: Common Crawl's index server (index.commoncrawl.org) is often overloaded, so this reads the raw index on
     data.commoncrawl.org instead: a binary search of cluster.idx with small range reads finds the few compressed
     blocks that hold jobs.ashbyhq.com / jobs.lever.co / (job-)boards.greenhouse.io, and only those are read.
  2. Screen: each unknown board's public job list (the same keyless APIs the collector uses), 6 at a time. Kept if a
     role passes the title rule + an explicit India / Bangalore / Hyderabad / worldwide location, or any role is
     located in India.
  3. Add: appended to ats_companies.json and logged in discovered_boards.json (via "common-crawl index"), under the
     shared state lock. The candidate's employer and job marketplaces are never added. Workable is never probed.

Usage:
  python discover_boards_commoncrawl.py                 # the 3 newest snapshots
  python discover_boards_commoncrawl.py --crawls 6      # more snapshots: more (older) boards
  python discover_boards_commoncrawl.py --dry           # screen and report, add nothing
Then a normal round collects their jobs (or: run collect_more.py).
"""
import argparse
import collections
import datetime
import json
import os
import re
import sys
import time
import zlib
from concurrent.futures import ThreadPoolExecutor

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(HERE)

UA = {"User-Agent": "job-board-research/1.0"}
CC_DATA = "https://data.commoncrawl.org/cc-index/collections/{c}/indexes/"
HOSTS = {"ashby": ["com,ashbyhq,jobs)/"], "lever": ["co,lever,jobs)/"],
         # EU-hosted Greenhouse boards (job-boards.eu.greenhouse.io: Veeam's Bangalore roles) are served by the same
         # boards-api.greenhouse.io, so the collector reads them as they are
         "greenhouse": ["io,greenhouse,boards)/", "io,greenhouse,job-boards)/",
                        "io,greenhouse,eu,boards)/", "io,greenhouse,eu,job-boards)/"],
         # Breezy / Recruitee boards are SUBDOMAINS (<co>.breezy.hr, <co>.recruitee.com); in the index's
         # host-reversed keys they sort together ("hr,breezy,<co>)/..."), so the same prefix scan finds them
         "breezy": ["hr,breezy,"], "recruitee": ["com,recruitee,"],
         # SmartRecruiters company pages are jobs.smartrecruiters.com/<Company>/<id>-<title> (and
         # careers.smartrecruiters.com/<Company>); the collector reads them from the public postings API
         "smartrecruiters": ["com,smartrecruiters,jobs)/", "com,smartrecruiters,careers)/"]}
SUBDOMAIN = {"breezy", "recruitee"}
GENTLE = SUBDOMAIN | {"smartrecruiters"}     # screened with 3 threads and a pause
NOT_BOARDS = {"embed", "api", "robots.txt", "favicon.ico", "static", "sitemap.xml",
              # the sites' own subdomains, never a company's board
              "www", "app", "apps", "help", "support", "blog", "status", "docs", "developer", "developers", "marketing",
              "attract", "assets", "cdn", "careers", "jobs", "mail", "go", "info", "partners", "marketplace", "login",
              "auth", "admin", "dashboard", "demo", "test", "staging", "sandbox", "community", "academy", "integrations"}
# never added: marketplaces that re-post other companies' roles
NEVER = {"jobgether", "weekday", "weekdayai", "mercor", "micro1", "turing", "crossover", "toptal", "andela",
         "remotebase", "uplers", "braintrust",
         "liftedanupworkcompany",     # Upwork's talent marketplace (contract gigs, AI-evaluation tasks)
         "jobsforhumanity"}           # re-posts other employers' roles
NAMES = {}                            # SmartRecruiters page id -> the employer's own name (for the skip list)
_OPEN = re.compile(r"india|bangalore|bengaluru|hyderabad|anywhere|worldwide|global|\bapac\b|\basia\b|^\s*remote\s*$", re.I)
_INDIA = re.compile(r"india|bangalore|bengaluru|hyderabad", re.I)

S = requests.Session()
S.headers.update(UA)


def _range(url, a, b, tries=5):
    for i in range(tries):
        try:
            r = S.get(url, headers={"Range": f"bytes={a}-{b}"}, timeout=60)
            if r.status_code in (200, 206):
                return r.content
        except requests.RequestException:
            pass
        time.sleep(5 * (i + 1))
    raise RuntimeError(f"could not read {url} [{a}-{b}]")


def _lines(idx, pos, n):
    raw = _range(idx, pos, pos + n).decode("utf-8", "replace")
    if pos:
        raw = raw[raw.find("\n") + 1:]
    return [x for x in raw.split("\n")[:-1] if x]


def _key(line):
    return line.split(" ", 1)[0]


def recent_crawls(n):
    r = S.get("https://index.commoncrawl.org/collinfo.json", timeout=60)
    return [x["id"] for x in r.json()[:n]]


def slugs_from_crawl(crawl, slugs, only=""):
    base = CC_DATA.format(c=crawl)
    idx = base + "cluster.idx"
    size = int(S.head(idx, timeout=30).headers["content-length"])
    for ats, prefixes in HOSTS.items():
        if ats not in slugs:
            continue
        for pre in prefixes:
            if only and only not in pre:
                continue
            lo, hi = 0, size
            while hi - lo > 16384:                   # the last position whose first full line sorts before `pre`
                mid = (lo + hi) // 2
                ls = _lines(idx, mid, 4096)
                if ls and _key(ls[0]) < pre:
                    lo = mid
                else:
                    hi = mid
            blocks, pos, prev, done = [], lo, None, False
            while not done:
                ls = _lines(idx, pos, 65536)
                if not ls:
                    break
                for line in ls:
                    k, f = _key(line), line.split("\t")
                    if k < pre:
                        prev = f
                        continue
                    if prev is not None:             # the block before the first match can hold matches too
                        blocks.append(prev)
                        prev = None
                    if not k.startswith(pre):
                        done = True
                        break
                    blocks.append(f)
                pos += 65536 - 2000
            seen = set()
            for f in blocks:
                cdx, off, ln = f[1], int(f[2]), int(f[3])
                if (cdx, off) in seen:
                    continue
                seen.add((cdx, off))
                data = zlib.decompress(_range(base + cdx, off, off + ln - 1), 16 + zlib.MAX_WBITS).decode("utf-8", "replace")
                for line in data.split("\n"):
                    k = _key(line)
                    if k.startswith(pre):
                        m = re.match(r"([a-z0-9][a-z0-9._-]*)", k[len(pre):])
                        if m and m.group(1) not in NOT_BOARDS:
                            slugs[ats].add(m.group(1))
            print(f"  {crawl} {pre:28} {len(seen):3} blocks -> {dict((k, len(v)) for k, v in slugs.items())}", flush=True)


def board_jobs(ats, slug):
    """[(title, location)] from the board's public job list, or None if it has no board."""
    H = {"User-Agent": "Mozilla/5.0"}
    try:
        if ats == "greenhouse":
            r = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", timeout=20, headers=H)
            if r.status_code != 200:
                return None
            return [(j.get("title") or "", (j.get("location") or {}).get("name") or "") for j in r.json().get("jobs") or []]
        if ats == "lever":
            r = requests.get(f"https://api.lever.co/v0/postings/{slug}?mode=json", timeout=20, headers=H)
            if r.status_code != 200 or not isinstance(r.json(), list):
                return None
            out = []
            for j in r.json():
                c = j.get("categories") or {}
                loc = " / ".join(dict.fromkeys(x for x in [c.get("location") or ""] + list(c.get("allLocations") or []) if x))
                if (j.get("workplaceType") or "") == "remote" and "remote" not in loc.lower():
                    loc = "Remote - " + loc
                out.append((j.get("text") or "", loc))
            return out
        if ats == "breezy":
            time.sleep(0.5)                          # one small site: stay gentle (a live worker applies there)
            r = requests.get(f"https://{slug}.breezy.hr/json", timeout=20, headers=H)
            if r.status_code != 200 or not isinstance(r.json(), list):
                return None
            out = []
            for j in r.json():
                lo = j.get("location") or {}
                rem = bool(lo.get("is_remote") or (lo.get("remote_details") or {}).get("value") == "remote")
                loc = lo.get("name") or ", ".join(x for x in (lo.get("city"), (lo.get("country") or {}).get("name")) if x)
                out.append((j.get("name") or "", ("Remote - " + loc) if rem and "remote" not in loc.lower() else loc))
            return out
        if ats == "recruitee":
            time.sleep(0.5)
            r = requests.get(f"https://{slug}.recruitee.com/api/offers/", timeout=20, headers=H)
            if r.status_code != 200:
                return None
            out = []
            for j in r.json().get("offers") or []:
                loc = j.get("location") or ", ".join(x for x in (j.get("city"), j.get("country")) if x)
                out.append((str(j.get("position") or j.get("title") or ""),
                            ("Remote - " + loc) if j.get("remote") and "remote" not in loc.lower() else loc))
            return out
        if ats == "smartrecruiters":
            # the postings API (not the DataDome-protected apply site), India postings only: that is what we apply to
            time.sleep(0.4)
            r = requests.get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                             params={"limit": 100, "country": "in"}, timeout=20, headers=H)
            if r.status_code != 200:
                return None
            out = []
            for j in r.json().get("content") or []:
                NAMES.setdefault(slug, ((j.get("company") or {}).get("name") or "").strip())
                lo = j.get("location") or {}
                loc = ", ".join(x for x in (lo.get("city"), lo.get("region"), "India") if x)
                out.append((j.get("name") or "", ("Remote - " + loc) if lo.get("remote") else loc))
            return out
        if ats == "ashby":
            r = requests.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=20, headers=H)
            if r.status_code != 200:
                return None
            out = []
            for j in r.json().get("jobs") or []:
                locs = [j.get("location") or ""] + [x.get("location") or "" for x in j.get("secondaryLocations") or []]
                loc = " / ".join(dict.fromkeys(x for x in locs if x))
                if j.get("isRemote") and "remote" not in loc.lower():
                    loc = "Remote - " + loc
                out.append((j.get("title") or "", loc))
            return out
    except (requests.RequestException, ValueError):
        return None
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--crawls", type=int, default=3, help="how many of the newest Common Crawl snapshots to read")
    ap.add_argument("--dry", action="store_true", help="screen and report; add nothing")
    ap.add_argument("--ats", default=",".join(HOSTS), help="which sites to look for (comma list): " + ", ".join(HOSTS))
    ap.add_argument("--prefix", default="", help="only index prefixes containing this text (e.g. ',eu,' for the EU hosts)")
    args = ap.parse_args()

    import gh_filler as F
    import gh_fastpath as g
    import prefs
    import statelock
    import apply_with_browser_use as a
    cfg = a.load_config()
    excluded = F._excluded_companies(cfg)

    want = [x.strip() for x in args.ats.split(",") if x.strip() in HOSTS]
    slugs = {k: set() for k in want}
    for crawl in recent_crawls(args.crawls):
        slugs_from_crawl(crawl, slugs, args.prefix)
    have = json.load(open("ats_companies.json", encoding="utf-8"))
    known = {k: {str(x).lower() for x in have.get(k, []) if isinstance(x, str)} for k in want}
    tasks = [(ats, s) for ats, ss in slugs.items() for s in sorted(ss) if s not in known[ats] and s not in NEVER]
    print(f"unknown boards to screen: {dict(collections.Counter(t[0] for t in tasks))}", flush=True)

    def fits(title, loc):
        return bool(_OPEN.search(loc or "") and F.title_ok(title) and prefs.location_ok(cfg, loc or "")
                    and g.india_open_role(loc, title) is not False and not F.too_senior(title, "", cfg.get("maxRequiredYears")))

    def screen(t):
        ats, slug = t
        js = board_jobs(ats, slug)
        if not js:
            return ats, slug, 0, 0, []
        ok = [(ti, lo) for ti, lo in js if fits(ti, lo)]
        return ats, slug, len(ok), sum(1 for _, lo in js if _INDIA.search(lo or "")), ok[:3]

    keep = []
    with ThreadPoolExecutor(max_workers=3 if set(want) <= GENTLE else 6) as ex:
        for i, (ats, slug, fit, ind, ex_) in enumerate(ex.map(screen, tasks), 1):
            url = {"greenhouse": f"https://job-boards.greenhouse.io/{slug}", "lever": f"https://jobs.lever.co/{slug}",
                   "ashby": f"https://jobs.ashbyhq.com/{slug}", "breezy": f"https://{slug}.breezy.hr",
                   "recruitee": f"https://{slug}.recruitee.com",
                   "smartrecruiters": f"https://jobs.smartrecruiters.com/{slug}"}[ats]
            if (fit or ind) and not F.is_excluded(url, slug, excluded) \
                    and not (NAMES.get(slug) and F.is_excluded(url, NAMES[slug], excluded)):
                keep.append((ats, slug, url, fit, ind, ex_))
            if i % 500 == 0:
                print(f"  screened {i}/{len(tasks)}: {len(keep)} kept", flush=True)
    print(f"kept {len(keep)} boards: {sum(k[3] for k in keep)} fitting roles now, {sum(k[4] for k in keep)} India roles")
    for ats, slug, url, fit, ind, ex_ in sorted(keep, key=lambda k: -k[3])[:15 if args.dry else None]:
        print(f"  {ats}:{slug} {NAMES.get(slug, '')!r}  fit={fit} india={ind}  {ex_[:2]}")
    if args.dry or not keep:
        return
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    with statelock.held():
        data = json.load(open("ats_companies.json", encoding="utf-8"))
        cur = {p: {str(t).lower() for t in data.get(p, []) if isinstance(t, str)} for p in HOSTS}
        log = json.load(open("discovered_boards.json", encoding="utf-8")) if os.path.exists("discovered_boards.json") else {}
        n = 0
        for ats, slug, url, fit, ind, _ in keep:
            if slug.lower() in cur[ats]:
                continue
            data.setdefault(ats, []).append(slug)
            cur[ats].add(slug.lower())
            log.setdefault(f"{ats}:{slug}", {"first_seen": now, "link": url,
                                             "via": f"common-crawl index (screened: {fit} fitting roles, {ind} India roles)"})
            n += 1
        statelock.atomic_json("ats_companies.json", data, indent=1)
        statelock.atomic_json("discovered_boards.json", log, indent=1)
    print(f"added {n} boards to ats_companies.json (logged in discovered_boards.json)")


if __name__ == "__main__":
    main()
