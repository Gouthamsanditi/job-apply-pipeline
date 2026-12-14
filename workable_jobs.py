#!/usr/bin/env python3
"""Workable's public job search (jobs.workable.com) as a source of REMOTE roles located in India.

WHY: every Workable posting carries a workplace type (remote / hybrid / on_site) and a country, and the
search filters on both — so "remote + India" is exactly the onlyRolesOpenToIndia pool, across every company
that hires through Workable (836 roles on ), not only the boards already tracked.

A search hit links to jobs.workable.com/view/..., not to the company's own apply page. The fast-path fills
apply.workable.com/<account>/j/<shortcode>/, so each hit is mapped:
  company.id (search)  == uid of apply.workable.com/api/v1/accounts/<subdomain>   -> the account
  title (+ India)      in the account's widget feed (api/v1/widget/accounts/<sub>) -> the shortcode
Anything ambiguous is dropped rather than guessed. Account lookups are cached in workable_accounts.json.

RATE LIMITS: Workable answers a burst with 429 and a day-long Retry-After (a parallel probe of ~280 slugs
on got the v3 jobs list blocked for 24h). Everything here is sequential and paced, and a 429
stops the whole source for the run (RateLimited) instead of retrying into a longer block.
"""
import os
import re
import json
import time

import requests
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "workable_accounts.json")
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0 Safari/537.36", "Accept": "application/json"}
SEARCH = "https://jobs.workable.com/api/v1/jobs"
PACE = 1.1          # seconds between requests to one Workable host


class RateLimited(Exception):
    pass


_last = {}


def _get(url, params=None, timeout=20):
    host = url.split("/")[2]
    wait = PACE - (time.time() - _last.get(host, 0))
    if wait > 0:
        time.sleep(wait)
    _last[host] = time.time()
    r = requests.get(url, params=params, headers=UA, timeout=timeout)
    if r.status_code == 429:
        raise RateLimited(f"{host} returned 429 (Retry-After {r.headers.get('Retry-After', '?')}s)")
    return r


def search(query="", location="India", workplace="remote", max_pages=60):
    """Every search hit (dicts as the API returns them), following nextPageToken."""
    out, token = [], None
    for _ in range(max_pages):
        p = {"query": query, "location": location, "workplace": workplace}
        if token:
            p["pageToken"] = token
        r = _get(SEARCH, p)
        if r.status_code != 200:
            break
        d = r.json()
        out.extend(d.get("jobs") or [])
        token = d.get("nextPageToken")
        if not token:
            break
    return out


def _slug_candidates(company):
    # "Müller`s Solutions" -> mullers (the ü was dropped: "mllers")
    title = unicodedata.normalize("NFKD", company.get("title") or "").encode("ascii", "ignore").decode().lower()
    site = (company.get("website") or "").lower()
    t = re.sub(r"\(.*?\)", " ", title)
    t = re.sub(r"[.,&'’!]", " ", t)
    t = re.sub(r"\b(inc|incorporated|ltd|limited|llc|llp|gmbh|corp|corporation|co|pvt|private|plc|s\.?a|b\.?v|ag|"
               r"technologies|technology|the)\b", " ", t)
    words = [w for w in re.split(r"[\s/]+", t) if w]
    cands = []
    if words:
        cands += ["".join(words), "-".join(words), words[0], "".join(words[:2]), "-".join(words[:2])]
    m = re.search(r"^(?:https?://)?(?:www\.|careers\.|jobs\.)?([a-z0-9-]+)\.", site)
    if m:
        cands.append(m.group(1))
    seen, out = set(), []
    for c in cands:
        c = re.sub(r"[^a-z0-9-]", "", c).strip("-")
        if len(c) >= 2 and c not in seen:
            seen.add(c)
            out.append(c)
    return out[:6]


def _twin_candidates(company):
    """Workable gives a name that is already taken a numbered twin: Weekday AI is "weekday-1", not "weekday" (another
    company). 74 relevant remote-India roles from 19 companies were dropped every round because only
    the plain names were tried."""
    return [f"{c}-{i}" for c in _slug_candidates(company)[:3] for i in (1, 2)]


def _site_slugs(company):
    """apply.workable.com/<account> links on the company's OWN website and careers page, for names no guess finds:
    Sleek is "careers-at-sleek", Brightforge "willowfield", ProArch "proarch-3" (found ). Not a Workable host,
    so no Workable rate limit; each slug is still checked against the account uid before it is used."""
    site = (company.get("website") or "").strip()
    if not site:
        return []
    if not site.startswith("http"):
        site = "https://" + site
    found = []
    for path in ("", "/careers", "/jobs"):
        try:
            r = requests.get(site.rstrip("/") + path, headers={"User-Agent": UA["User-Agent"]}, timeout=12)
        except requests.RequestException:
            continue
        for slug in re.findall(r"apply\.workable\.com/([a-z0-9][a-z0-9-]+)", r.text.lower()):
            if slug not in ("j", "api") and slug not in found:
                found.append(slug)
        if found:
            break
    return found[:3]


def _load_cache():
    try:
        return json.load(open(CACHE, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# cache marks for a company with no account found yet, by how far the search got: "" = plain names (before
# ), "-" = plain + numbered twins, NO_ACCOUNT = all of those + its own website. A miss resumes where it stopped.
NO_ACCOUNT = "--"
_STEPS = {None: ("plain", "twins", "site"), "": ("twins", "site"), "-": ("site",)}


def resolve_account(company, cache):
    """The Workable subdomain whose account uid IS the search hit's company id, or None. Caches misses too."""
    uid = company.get("id") or ""
    if not uid:
        return None
    state = cache.get(uid)
    if state not in _STEPS:
        return None if state == NO_ACCOUNT else state
    found = None
    for step in _STEPS[state]:
        slugs = {"plain": _slug_candidates, "twins": _twin_candidates, "site": _site_slugs}[step](company)
        for slug in slugs:
            r = _get(f"https://apply.workable.com/api/v1/accounts/{slug}")
            if r.status_code == 200 and (r.json() or {}).get("uid") == uid:
                found = slug
                break
        if found:
            break
    cache[uid] = found or NO_ACCOUNT
    json.dump(cache, open(CACHE, "w", encoding="utf-8"), indent=1, sort_keys=True)
    return found


_feeds = {}


NAMES = os.path.join(HERE, "workable_names.json")   # account subdomain -> the employer's display name


def account_names():
    try:
        return json.load(open(NAMES, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def account_name(sub):
    return account_names().get(sub)


def _remember_name(sub, name):
    """tracked accounts were recorded under their subdomain ("northpeak") while the job-board search
    records the same employer by name ("Greenfield"), so the per-company limit counted two employers and 6
    applications went to one in a night. The feed already carries the name: kept here (no extra request)."""
    name = re.sub(r"\s+", " ", str(name or "")).strip()
    if not name or account_names().get(sub) == name:
        return
    try:
        import statelock
        with statelock.held():
            d = account_names()
            d[sub] = name
            statelock.atomic_json(NAMES, d)
    except Exception:
        pass                                   # a convenience: never break a collection over it


def widget_jobs(sub):
    if sub not in _feeds:
        r = _get(f"https://apply.workable.com/api/v1/widget/accounts/{sub}")
        d = (r.json() or {}) if r.status_code == 200 else {}
        _feeds[sub] = d.get("jobs", []) if isinstance(d, dict) else []
        if isinstance(d, dict) and d.get("name"):
            _remember_name(sub, d["name"])
    return _feeds[sub]


def _norm(t):
    return re.sub(r"\s+", " ", str(t or "")).strip().lower()


WHY = {}     # why each dropped hit could not be mapped (url -> reason), written to workable_unmapped.json


def apply_url(hit, cache):
    """https://apply.workable.com/<sub>/j/<shortcode>/ for a search hit, or None when it can't be pinned down."""
    key = hit.get("id") or hit.get("url") or hit.get("title")
    sub = resolve_account(hit.get("company") or {}, cache)
    if not sub:
        # no public apply.workable.com page for this employer -> its job-board page, which carries the
        # same Workable form (the apply step opens it with "Apply now"). Same-title ambiguity below is still
        # dropped: there the role may already have been applied to under its account URL.
        if re.search(r"jobs\.workable\.com/view/[A-Za-z0-9]{6,}", hit.get("url") or ""):
            return hit["url"]
        WHY[key] = "no Workable account found for the company"
        return None
    feed = widget_jobs(sub)
    same = [j for j in feed if _norm(j.get("title")) == _norm(hit.get("title"))
            and (j.get("country") or "").lower() in ("india", "")]
    if len(same) > 1:     # same title twice: only the remote one(s) can be this hit
        same = [j for j in same if j.get("telecommuting")]
    if len(same) != 1:
        titled = [j for j in feed if _norm(j.get("title")) == _norm(hit.get("title"))]
        WHY[key] = (f"account {sub}: " + ("title not in its job feed" if not titled else
                    f"{len(titled)} same-title jobs, countries {sorted({(j.get('country') or '-') for j in titled})}, "
                    f"remote flags {sorted({bool(j.get('telecommuting')) for j in titled})}") + f" (feed has {len(feed)} jobs)")
        return None
    return f"https://apply.workable.com/{sub}/j/{same[0]['shortcode']}/"


def strip_html(h):
    t = re.sub(r"<(br|/p|/li|/h\d)\s*/?>", "\n", str(h or ""), flags=re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"&nbsp;", " ", t)
    t = re.sub(r"&amp;", "&", t)
    return re.sub(r"[ \t]+", " ", t).strip()


def india_remote_jobs(title_ok=None, log=print, workplaces=("remote",), loc_ok=None):
    """[(hit, apply_url)] for every Workable role in India of the given workplace types (remote / on_site / hybrid)
    whose title passes `title_ok` and whose "city, India" passes `loc_ok` (prefs.location_ok for on-site setups)."""
    cache = _load_cache()
    hits = []
    for wp in workplaces:
        try:
            hits += [h for h in search(workplace=wp) if h.get("workplace") == wp]
        except RateLimited as e:
            log(f"  ! workable search stopped: {e}")
            break
    hits = [h for h in hits if ((h.get("location") or {}).get("countryName") or "") == "India"
            and (loc_ok is None or loc_ok(f"{(h.get('location') or {}).get('city') or ''}, India"
                                          + (", Remote" if h.get("workplace") == "remote" else ", Hybrid" if h.get("workplace") == "hybrid" else "")))]
    keep = [h for h in hits if title_ok is None or title_ok(h.get("title") or "")]
    log(f"  workable search: {len(hits)} {'/'.join(workplaces)} roles in India, {len(keep)} with a relevant title")
    out, unmapped = [], 0
    for h in keep:
        try:
            u = apply_url(h, cache)
        except RateLimited as e:
            log(f"  ! workable account lookups stopped: {e}")
            break
        except requests.RequestException:
            u = None
        if u:
            out.append((h, u))
        else:
            unmapped += 1
    log(f"  workable search: {len(out)} mapped to their apply page, {unmapped} could not be pinned down (dropped)")
    try:                      # the dropped ones and why, for diagnosis (no extra requests)
        dropped = [{"title": h.get("title"), "company": (h.get("company") or {}).get("title"),
                    "company_website": (h.get("company") or {}).get("website"), "hit_url": h.get("url"),
                    "hit_keys": sorted(h.keys()), "why": WHY.get(h.get("id") or h.get("url") or h.get("title"), "?")}
                   for h in keep if not any(h is x for x, _ in out)]
        json.dump({"at": time.strftime("%Y-%m-%d %H:%M"), "dropped": dropped},
                  open(os.path.join(HERE, "workable_unmapped.json"), "w", encoding="utf-8"), indent=1)
    except Exception:
        pass
    return out


if __name__ == "__main__":
    import collect_external_jobs as cej
    rows = india_remote_jobs(title_ok=lambda t: bool(cej._RELEVANCE_RE.search(t)))
    for h, u in rows:
        print(f"  {h['company']['title'][:28]:<28} | {h['title'][:60]:<60} | {u}")
