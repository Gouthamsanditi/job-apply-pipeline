#!/usr/bin/env python3
"""Where the candidate works — the pipeline's location policy in one place .

The pipeline was written for one candidate who works REMOTELY from India and never relocates. A second user wants
ON-SITE roles in chosen Indian cities. Everything location-dependent asks this module instead of assuming remote:

  config  workModes:  [remote] | [onsite] | [onsite, hybrid] | [remote, onsite, hybrid] ...   (default [remote])
          workCities: [Hyderabad, Bangalore]          cities an on-site / hybrid role may be in (aliases understood)

With the default (workModes absent or [remote]) every function here reproduces the original remote-only behaviour
exactly, so an existing remote-only setup is unchanged.
"""
import re

# canonical city -> spellings seen in postings ("Bengaluru, Karnataka", "Bangalore Urban", "Secunderabad")
CITY_ALIASES = {
    "bangalore": ["bangalore", "bengaluru", "banglore"],
    "hyderabad": ["hyderabad", "secunderabad", "hitec city", "hitech city", "gachibowli"],
    "mumbai": ["mumbai", "bombay", "navi mumbai", "thane", "powai"],
    "delhi": ["delhi", "new delhi", "delhi ncr", "ncr"],
    "gurgaon": ["gurgaon", "gurugram"],
    "noida": ["noida", "greater noida"],
    "pune": ["pune"],
    "chennai": ["chennai", "madras"],
    "kolkata": ["kolkata", "calcutta"],
    "ahmedabad": ["ahmedabad"],
    "kochi": ["kochi", "cochin"],
    "coimbatore": ["coimbatore"],
    "jaipur": ["jaipur"],
    "indore": ["indore"],
    "chandigarh": ["chandigarh", "mohali"],
    "trivandrum": ["trivandrum", "thiruvananthapuram"],
}
_ALIAS_TO_CITY = {a: c for c, al in CITY_ALIASES.items() for a in al}
ALL_INDIAN_CITY_RX = re.compile(r"\b(" + "|".join(sorted(map(re.escape, _ALIAS_TO_CITY), key=len, reverse=True)) + r")\b", re.I)

REMOTE_RX = re.compile(r"remote|anywhere|work from home|\bwfh\b|home[\s-]?based|telecommut", re.I)
HYBRID_RX = re.compile(r"hybrid", re.I)
ONSITE_RX = re.compile(r"on[\s-]?site|in[\s-]office|office[\s-]based|in[\s-]person", re.I)


def modes(cfg):
    m = {str(x).strip().lower().replace("-", "").replace(" ", "") for x in (cfg.get("workModes") or ["remote"])}
    return {"onsite" if x in ("onsite", "office", "inoffice") else x for x in m} or {"remote"}


def remote_only(cfg):
    return modes(cfg) == {"remote"}


def canonical_city(name):
    n = str(name or "").strip().lower()
    return _ALIAS_TO_CITY.get(n, n)


def cities(cfg):
    """canonical names of the cities an on-site / hybrid role may be in"""
    return list(dict.fromkeys(canonical_city(c) for c in (cfg.get("workCities") or []) if str(c).strip()))


def city_terms(cfg):
    return [a for c in cities(cfg) for a in CITY_ALIASES.get(c, [c])]


def cities_in(text):
    """canonical Indian cities named in a text"""
    return {_ALIAS_TO_CITY[m.group(1).lower()] for m in ALL_INDIAN_CITY_RX.finditer(text or "")}


def mentions_my_city(cfg, text):
    t = (text or "").lower()
    return any(re.search(r"\b" + re.escape(a) + r"\b", t) for a in city_terms(cfg))


def location_ok(cfg, text):
    """May a role at this location be applied to? Remote-only setups keep the original test (any remote mention)."""
    t = text or ""
    if remote_only(cfg):
        return bool(REMOTE_RX.search(t))
    m = modes(cfg)
    remote, hybrid = bool(REMOTE_RX.search(t)), bool(HYBRID_RX.search(t))
    if remote and "remote" in m:
        return True        # a remote option is a remote role (a remote + office setup keeps every remote role, )
    if mentions_my_city(cfg, t):
        if hybrid:
            return "hybrid" in m
        if remote:
            return "remote" in m
        return "onsite" in m or "hybrid" in m        # a bare city is an on-site role (or unspecified)
    return False


def office_role(cfg, text):
    """Is this an in-office / hybrid role in one of the chosen cities? A role that says remote (and not hybrid) is a
    remote role even when it names a city ("Remote - Bengaluru"); a bare city is an office role."""
    t = text or ""
    if remote_only(cfg) or not mentions_my_city(cfg, t):
        return False
    return bool(HYBRID_RX.search(t) or ONSITE_RX.search(t) or not REMOTE_RX.search(t))


def for_job(cfg, text):
    """The config to answer ONE job's form with (Alex opened office roles in Bangalore / Hyderabad
    while keeping remote roles). A setup with both remote and office modes answers a remote job exactly as the
    remote-only setup did, and an office job in a chosen city as the on-site setup does. `_officeCities` tells the
    remote rules that moving to / working in a chosen city is fine (the candidate will relocate to Bangalore)."""
    m = modes(cfg)
    if remote_only(cfg) or "remote" not in m or not (m & {"onsite", "hybrid"}):
        return cfg                                   # one kind of setup only: nothing to choose
    out = dict(cfg)
    if office_role(cfg, text):
        out["workModes"] = sorted(m & {"onsite", "hybrid"})
    else:
        out["workModes"] = ["remote"]
        out["_officeCities"] = cities(cfg)
    return out


def job_city(cfg, text):
    """The chosen city a role is in, spelled as the posting spells it ("Bengaluru"), or ''."""
    t = (text or "").lower()
    for c in cities(cfg):
        for a in CITY_ALIASES.get(c, [c]):
            if re.search(r"\b" + re.escape(a) + r"\b", t):
                return a.title()
    return ""


def location_conflict(cfg, text):
    """Why a form's own location rules the role out for a non-remote setup, or None. Only a CLEAR mismatch counts
    (a form that says just "India" or nothing at all is not one — the store's location already passed)."""
    if remote_only(cfg):
        return None
    t = text or ""
    m = modes(cfg)
    named = cities_in(t)
    if named and not (named & set(cities(cfg))):
        return f"the role is in {', '.join(sorted(c.title() for c in named))}, not {label(cfg)}"
    if REMOTE_RX.search(t) and not HYBRID_RX.search(t) and "remote" not in m and not mentions_my_city(cfg, t):
        return f"the role is remote; you chose {label(cfg)}"
    return None


def label(cfg):
    """'on-site in Hyderabad or Bangalore' — for notes, prompts and the dashboard"""
    m = modes(cfg)
    names = [c.title() for c in cities(cfg)]
    where = " or ".join(names) if names else "their city"
    parts = []
    if "onsite" in m:
        parts.append(f"on-site in {where}")
    if "hybrid" in m:
        parts.append(f"hybrid in {where}")
    if "remote" in m:
        parts.append("remote")
    return ", ".join(parts) or "remote"


def policy_text(cfg):
    """The location / work-authorization rules the answer model and the verifier are given."""
    home = ", ".join(p for p in ((cfg.get("personalInfo") or {}).get("City"), "India") if p)
    if remote_only(cfg):
        return ("- Work authorization: the candidate is an Indian citizen, authorized to work in India only, and\n"
                "  needs visa sponsorship for any role based outside India. Decide per the job's location.\n"
                "- Location: the candidate works REMOTELY FROM INDIA ONLY and will NOT relocate, even with visa\n"
                "  sponsorship. Answer relocation, in-office, hybrid and \"will you be based in X\" questions accordingly.")
    return ("- Work authorization: the candidate is an Indian citizen, authorized to work in India only, and\n"
            "  needs visa sponsorship for any role based outside India.\n"
            f"- Location: the candidate lives in {home} and wants roles that are {label(cfg)}, India. They WILL work\n"
            f"  from the office (in-person / on-site / hybrid attendance: Yes) in {' or '.join(c.title() for c in cities(cfg)) or 'those cities'},\n"
            "  and will move between those cities if needed, but will NOT relocate to any other city or country.\n"
            "  Answer in-office, commute, relocation and \"will you be based in X\" questions accordingly.\n"
            "- Work mode (the candidate's words: \"Prefer hybrid\"): when asked which work mode / arrangement the candidate prefers or\n"
            "  which option describes the candidate, choose HYBRID when it is offered, otherwise on-site in those cities. NEVER choose\n"
            "  or write \"remote only\" / \"looking for remote\" / \"not willing to relocate\" for a role that is on-site or\n"
            f"  hybrid. A \"Local\" option only when the job is in {home.split(',')[0]}; for a job in another of those cities\n"
            "  choose the \"willing to relocate\" option.")


def verify_text(cfg):
    """The verifier's blocker rule about location."""
    if remote_only(cfg):
        return ("- any answer implying the candidate will relocate or work on-site: they work remotely from India\n"
                "  only and will not relocate, even with sponsorship")
    towns = ' or '.join(c.title() for c in cities(cfg))
    # "5 days in-office in our Bengaluru/Pune office. Comfortable?" -> Yes was held as "implies Pune"
    return (f"- any answer saying the candidate wants remote only, or is not willing to relocate, on a role that is on-site or hybrid\n"
            f"  in {towns} (the candidate's rule: hybrid first, never remote-only)\n"
            f"- any answer refusing in-office / on-site work in {towns} (the candidate wants\n"
            f"  {label(cfg)}), or implying they will relocate anywhere else. NOT a blocker: 'Yes' to an office question\n"
            f"  that names {towns} together with another city ('our Bengaluru/Pune office') when the JOB's listed location\n"
            f"  is {towns}: the yes is about that office. Also NOT a blocker: 'Yes' to a plain 'are you willing to relocate?'\n"
            f"  (no other place named) when the JOB is in {towns}: the candidate will move between those cities, so the yes is true,\n"
            f"  and for this role no move is needed (held as 'could imply broader relocation')")
