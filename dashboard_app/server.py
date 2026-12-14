#!/usr/bin/env python3
"""Job Pipeline dashboard — a local web app to set up and run the pipeline without touching code .

    python dashboard_app/server.py            # serves http://127.0.0.1:8765 and opens it in the browser

Everything is local: the page talks only to this server, which reads and writes the pipeline's own files
(config.yaml, candidate_answers.json, ...) and starts the same scripts the command line uses, detached, with logs in
logs/. It binds 127.0.0.1 only. Stdlib + the pipeline's own dependencies (PyYAML, pypdf); nothing else.
"""
import os
import re
import ast
import csv
import sys
import json
import time
import glob
import signal
import shutil
import hashlib
import threading
import subprocess
import webbrowser
from collections import Counter
from datetime import datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qsl

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import yaml  # noqa: E402

PORT = int(os.environ.get("JOB_PIPELINE_PORT", "8765"))
CONFIG = os.path.join(ROOT, "config.yaml")
SETTINGS = os.path.join(ROOT, "dashboard_settings.json")
RUNS = os.path.join(ROOT, "dashboard_runs.json")
LOGS = os.path.join(ROOT, "logs")
PY = sys.executable
SECRET_KEYS = ("anthropicApiKey", "openaiApiKey", "emailAppPassword", "password")
LIST_KEYS = ("positions", "workCities", "excludeCompanies", "companyBlacklist", "titleBlacklist", "roundSources", "workModes")
os.makedirs(LOGS, exist_ok=True)
_lock = threading.Lock()


# ================================================================================================ files
def load_json(path, default):
    try:
        return json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    json.dump(data, open(tmp, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def load_config():
    try:
        return yaml.safe_load(open(CONFIG, encoding="utf-8")) or {}
    except OSError:
        return {}


def save_config(cfg):
    tmp = CONFIG + ".tmp"
    yaml.safe_dump(cfg, open(tmp, "w", encoding="utf-8"), sort_keys=False, allow_unicode=True, width=120)
    os.replace(tmp, CONFIG)


def settings():
    s = load_json(SETTINGS, {})
    s.setdefault("rounds", {"enabled": False, "times": ["10:00", "21:00"]})
    s.setdefault("inbox", {"enabled": False, "times": ["09:00", "18:00"]})
    s.setdefault("applyLimit", 60)
    s.setdefault("notifications", True)
    return s


def mask(v):
    v = str(v or "")
    return ("•" * 8 + v[-4:]) if len(v) > 8 else ("•" * len(v))


def notify(title, text):
    if not settings().get("notifications"):
        return
    try:
        subprocess.run(["osascript", "-e", f'display notification {json.dumps(text)} with title {json.dumps(title)}'],
                       capture_output=True, timeout=5)
    except Exception:
        pass


# ================================================================================================ fit criteria
def fit_criteria(cfg):
    """The AI fit filter's instructions, written from the profile and preferences (regenerated on every save)."""
    import prefs
    emp, edu = cfg.get("employment") or {}, cfg.get("education") or {}
    years = (cfg.get("experience") or {}).get("totalYearsExperience") or 0
    maxy = cfg.get("maxRequiredYears")
    roles = ", ".join(cfg.get("positions") or []) or "software / AI engineering"
    snap = (f"{emp.get('title') or 'engineer'}"
            + (f" at {emp.get('company')}" if emp.get("company") else "")
            + (f"; {edu.get('degree', '')} {edu.get('discipline', '')}, {edu.get('school', '')}".rstrip(", ") if edu.get("school") else "")
            + f"; about {years} years of experience")
    if prefs.remote_only(cfg):
        loc = ("REMOTE ONLY: the candidate wants fully remote roles. SKIP onsite, hybrid or office-based roles. The candidate "
               "is in India with no visa sponsorship: SKIP remote roles that hard-require another country's citizenship or work "
               "authorization.")
    else:
        loc = (f"LOCATION: the candidate wants roles that are {prefs.label(cfg)}, India. SKIP roles based in any other city or "
               f"country{'' if 'remote' in prefs.modes(cfg) else ', and fully remote roles'}. The candidate is an Indian citizen.")
    sen = (f"SKIP Staff / Principal / Lead / Director-level roles and roles that require more than {maxy} years of experience. "
           if maxy else "")
    return f"""Decide APPLY or SKIP for this candidate. The candidate's resume (in the user message) is the source of truth.

GUIDING PRINCIPLE: Missing a relevant role is far more costly than applying to a marginal one. APPLY by default for anything in or adjacent to the candidate's field, and SKIP ONLY when the role clearly matches a SKIP rule below. When genuinely uncertain, APPLY.

CANDIDATE SNAPSHOT (the resume overrides this if they differ): {snap}. Target roles: {roles}.

APPLY if the role is an individual-contributor position in or adjacent to the target roles above. {sen}Also APPLY to adjacent roles where the candidate meets about half the requirements or has clearly transferable skills.

SKIP ONLY IF the role clearly is one of these:
1) PRIMARILY people-management or executive (Manager / Director / VP / Head managing direct reports).
2) A NON-ENGINEERING function: sales, marketing, HR / recruiting, finance, non-technical product / program / project management, pure design, teaching.
3) A pure data / BI analyst or reporting role with no modeling or coding.
4) A hardware / low-level domain the candidate has no background in (embedded, firmware, VLSI, analog electronics).
5) Explicitly requires a PhD, or is a postdoc / academic research role.
6) {loc}

Be decisive. Salary and compensation are NOT reasons to skip."""


def derived(cfg):
    """Fields the pipeline needs that follow from the dashboard's choices."""
    import prefs
    cities = [c.title() for c in prefs.cities(cfg)]
    remote = "remote" in prefs.modes(cfg)
    cfg["remote"] = prefs.remote_only(cfg)
    cfg["locations"] = (["Remote"] if prefs.remote_only(cfg)
                        else [f"{c}, India" for c in cities] + (["Remote"] if remote else []))
    cfg["locationKeywords"] = ["remote"] if prefs.remote_only(cfg) else [t for c in prefs.cities(cfg) for t in prefs.CITY_ALIASES.get(c, [c])]
    cfg["salaryMinimum"] = (cfg.get("experience") or {}).get("expectedCompensation") or cfg.get("salaryMinimum")
    cfg["currentSalary"] = (cfg.get("experience") or {}).get("currentCompensation") or cfg.get("currentSalary")
    cfg["emailAddress"] = cfg.get("emailAddress") or cfg.get("email")
    emp = (cfg.get("employment") or {}).get("company")
    cfg["companyBlacklist"] = list(dict.fromkeys([c for c in (cfg.get("companyBlacklist") or []) if c] + ([emp] if emp else [])))
    if "customCriteria" not in cfg and (cfg.get("jobPreferences") or {}).get("criteria"):
        cfg["customCriteria"] = True           # a hand-written config (Alex's own): its criteria are never replaced
    if not cfg.get("customCriteria"):          # her own wording is kept; otherwise rewritten from the settings
        cfg.setdefault("jobPreferences", {})["criteria"] = fit_criteria(cfg)
    return cfg


# ================================================================================================ status / setup
def resume_info(cfg):
    p = (cfg.get("uploads") or {}).get("resume") or ""
    ap = os.path.join(ROOT, p) if p else ""
    return {"path": p, "name": os.path.basename(p), "exists": bool(p) and os.path.exists(ap),
            "updated": datetime.fromtimestamp(os.path.getmtime(ap)).strftime("%Y-%m-%d %H:%M") if p and os.path.exists(ap) else ""}


def photo_info(cfg):
    p = (cfg.get("uploads") or {}).get("photo") or ""
    ap = os.path.join(ROOT, p) if p else ""
    return {"name": os.path.basename(p), "exists": bool(p) and os.path.exists(ap)}


def save_photo(filename, data):
    """An optional headshot, attached wherever a form requires a photo (Harborpeak & co. were held for want of one)."""
    ext = ".jpg" if data[:3] == b"\xff\xd8\xff" else ".png" if data[:8] == b"\x89PNG\r\n\x1a\n" else None
    if not ext:
        raise ValueError("Use a JPG or PNG photo.")
    if len(data) > 5_000_000:
        raise ValueError("That photo is over 5 MB. Use a smaller one.")
    cfg = load_config()
    pi = cfg.get("personalInfo") or {}
    import unicodedata
    base = unicodedata.normalize("NFKD", "_".join(x for x in (pi.get("First Name"), pi.get("Last Name")) if x) or "My")
    base = re.sub(r"[^A-Za-z0-9_-]+", "_", base.encode("ascii", "ignore").decode()).strip("_") or "My"
    os.makedirs(os.path.join(ROOT, "resume"), exist_ok=True)
    for old in glob.glob(os.path.join(ROOT, "resume", "*_Photo.*")):
        os.remove(old)
    path = os.path.join("resume", f"{base}_Photo{ext}")
    open(os.path.join(ROOT, path), "wb").write(data)
    with _lock:
        cfg = load_config()
        cfg.setdefault("uploads", {})["photo"] = "./" + path
        save_config(cfg)
    return {"ok": True, "name": os.path.basename(path)}


def checklist(cfg):
    import prefs
    pi = cfg.get("personalInfo") or {}
    items = [
        ("Your name, phone, city and GitHub / portfolio link",
         all(pi.get(k) for k in ("First Name", "Last Name", "Mobile Phone Number", "City", "Website"))),
        ("Email address", bool(cfg.get("email"))),
        ("Résumé (PDF)", resume_info(cfg)["exists"]),
        ("Education", bool((cfg.get("education") or {}).get("school"))),
        ("Experience and salary", bool((cfg.get("experience") or {}).get("expectedCompensation"))),
        ("Job preferences", bool(cfg.get("positions")) and bool(prefs.modes(cfg))),   # no workModes = remote
        ("Gmail app password (for verification codes and the inbox check)", bool(cfg.get("emailAppPassword"))),
        ("AI keys", bool(cfg.get("anthropicApiKey")) and bool(cfg.get("openaiApiKey"))),
    ]
    return [{"label": l, "done": bool(d)} for l, d in items]


def state():
    cfg = load_config()
    pub = {k: (mask(v) if k in SECRET_KEYS and v else v) for k, v in cfg.items() if k != "jobPreferences"}
    pub["_has"] = {k: bool(cfg.get(k)) for k in SECRET_KEYS}
    return {"config": pub, "resume": resume_info(cfg), "photo": photo_info(cfg), "checklist": checklist(cfg), "settings": settings(),
            "runs": runs_status(), "outside": bool(outside_runs()),
            "criteria": (cfg.get("jobPreferences") or {}).get("criteria", ""),
            "customCriteria": bool(cfg["customCriteria"]) if "customCriteria" in cfg
            else bool((cfg.get("jobPreferences") or {}).get("criteria")),       # a hand-written config: its own text
            "autoCriteria": fit_criteria(cfg)}


def merge(dst, src):
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            merge(dst[k], v)
        else:
            dst[k] = v
    return dst


def update_config(patch):
    with _lock:
        cfg = load_config()
        if patch.get("roundSources") == []:      # no source at all can only be a half-loaded form: keep them
            patch.pop("roundSources")
        for k in SECRET_KEYS:                      # a masked or empty secret means "keep the stored one"
            if k in patch and (not patch[k] or str(patch[k]).startswith("•")):
                patch.pop(k)
        merge(cfg, patch)
        for k in LIST_KEYS:                        # a list typed as "a, b" is still a list
            if isinstance(cfg.get(k), str):
                cfg[k] = [x.strip() for x in cfg[k].split(",") if x.strip()]
        save_config(derived(cfg))
    return state()


def set_criteria(custom, text=""):
    """The fit filter's instructions: her own text (kept as written), or automatic (rewritten from the settings)."""
    with _lock:
        cfg = load_config()
        if custom:
            text = (text or "").strip()
            if len(text) < 80:
                raise ValueError("Those instructions are too short to steer the AI. Describe which jobs to apply to and which to skip.")
            cfg["customCriteria"] = True
            cfg.setdefault("jobPreferences", {})["criteria"] = text[:20000]
        else:
            cfg["customCriteria"] = False
        save_config(derived(cfg))
    return state()


# ================================================================================================ import / export
# settings a config.yaml may bring in (the same format as the original pipeline's config.yaml)
IMPORT_KEYS = {
    "personalInfo": "personal details", "email": "email", "emailAddress": "Gmail address", "education": "education",
    "universityGpa": "CGPA", "employment": "current job", "experience": "experience and salary",
    "noticePeriod": "notice period", "eeo": "diversity answers", "languages": "languages",
    "additionalContext": "notes for the AI", "positions": "job titles", "workModes": "work mode",
    "workCities": "cities", "maxRequiredYears": "seniority limit", "enableCompanySizeFilter": "company-size filter",
    "companySizeFilter": "company sizes", "companySizeIncludeUnknown": "unknown company sizes",
    "excludeCompanies": "companies to skip", "companyBlacklist": "companies to skip", "titleBlacklist": "titles to skip",
    "roundSources": "job sources", "assumeWhenClose": "AI answers close questions",
    "oneApplicationPerCompany": "one application per company", "jobTypes": "job types",
    "onlyRolesOpenToIndia": "India-only check", "willingToRelocate": "relocation", "countryIndeed": "Indeed country",
    "experienceLevel": "experience levels", "attestAiPolicy": "AI-policy attestations",
}
IMPORT_SECRETS = {"anthropicApiKey": "Anthropic key", "openaiApiKey": "OpenAI key", "emailAppPassword": "Gmail app password"}
# machine-specific or worked out from the settings: never taken from another file
NOT_IMPORTED = {"uploads", "textResume", "outputFileDirectory", "jsonOutputFile", "atsCompaniesFile", "locations",
                "locationKeywords", "remote", "password", "browserCdpUrl", "cdpChromeProfile", "cdpChromeBinary"}


def import_yaml(text, include_secrets=True, include_criteria=False):
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ValueError(f"That file is not valid YAML ({str(e).splitlines()[0][:120]}).")
    if not isinstance(data, dict) or not any(k in data for k in list(IMPORT_KEYS) + list(IMPORT_SECRETS)):
        raise ValueError("That file does not look like a Job Pipeline settings file (config.yaml).")
    imported, notes = [], []
    with _lock:
        cfg = load_config()
        for k, v in data.items():
            if k in IMPORT_KEYS and v not in (None, "", [], {}):
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    merge(cfg[k], {kk: vv for kk, vv in v.items() if vv not in (None, "")})
                else:
                    cfg[k] = v
                imported.append(IMPORT_KEYS[k])
            elif k in IMPORT_SECRETS and v:
                if include_secrets:
                    cfg[k] = v
                    imported.append(IMPORT_SECRETS[k])
                else:
                    notes.append(f"{IMPORT_SECRETS[k]} in the file was not imported (you chose to keep yours).")
        # older config files: no workModes, a remote switch and salary at the top level
        if "workModes" not in data and "remote" in data:
            cfg["workModes"] = ["remote"] if data.get("remote") else (cfg.get("workModes") or ["onsite"])
            imported.append("work mode (from its remote setting)")
            if data.get("remote"):
                notes.append("The file is set to remote-only roles. Change Where in Job preferences if that is not what you want.")
        exp = cfg.setdefault("experience", {})
        if data.get("salaryMinimum") and not exp.get("expectedCompensation"):
            exp["expectedCompensation"] = data["salaryMinimum"]
        if data.get("currentSalary") and not exp.get("currentCompensation"):
            exp["currentCompensation"] = data["currentSalary"]
        crit = (data.get("jobPreferences") or {}).get("criteria") if isinstance(data.get("jobPreferences"), dict) else None
        if crit and include_criteria:
            cfg["customCriteria"] = True
            cfg.setdefault("jobPreferences", {})["criteria"] = str(crit)[:20000]
            imported.append("AI job-choice instructions")
        elif crit:
            notes.append("The file's AI job-choice instructions were not used; yours stay automatic.")
        if (data.get("uploads") or {}).get("resume") if isinstance(data.get("uploads"), dict) else None:
            notes.append("A settings file does not carry the résumé itself: upload the PDF under Résumé.")
        for k in LIST_KEYS:
            if isinstance(cfg.get(k), str):
                cfg[k] = [x.strip() for x in cfg[k].split(",") if x.strip()]
        save_config(derived(cfg))
    ignored = sorted(k for k in data if k not in IMPORT_KEYS and k not in IMPORT_SECRETS and k not in NOT_IMPORTED
                     and k not in ("jobPreferences", "salaryMinimum", "currentSalary"))
    return {"imported": list(dict.fromkeys(imported)), "notes": notes, "ignored": ignored, "state": state()}


def export_yaml(with_secrets=False):
    cfg = load_config()
    out = {k: v for k, v in cfg.items() if k != "password" and (with_secrets or k not in SECRET_KEYS)}
    return yaml.safe_dump(out, sort_keys=False, allow_unicode=True, width=120).encode("utf-8")


def save_resume(filename, data):
    cfg = load_config()
    if not data.startswith(b"%PDF"):
        raise ValueError("That file is not a PDF. Export your résumé as PDF and upload it again.")
    pi = cfg.get("personalInfo") or {}
    base = "_".join(x for x in (pi.get("First Name"), pi.get("Last Name")) if x) or os.path.splitext(filename)[0]
    import unicodedata                                  # "Résumé" -> "Resume", not "R_sum_"
    base = unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode()
    base = re.sub(r"[^A-Za-z0-9_-]+", "_", base).strip("_")
    base = re.sub(r"[_-]*(resume|cv)$", "", base, flags=re.I) or "My"    # "Alex_Resume" -> "Alex", not "..._Resume_Resume"
    name = base + "_Resume.pdf"
    os.makedirs(os.path.join(ROOT, "resume"), exist_ok=True)
    path = os.path.join("resume", name)
    open(os.path.join(ROOT, path), "wb").write(data)
    from pypdf import PdfReader
    text = "\n".join((p.extract_text() or "") for p in PdfReader(os.path.join(ROOT, path)).pages)
    open(os.path.join(ROOT, "resume", "resume.txt"), "w", encoding="utf-8").write(text)
    with _lock:
        cfg = load_config()
        cfg.setdefault("uploads", {})["resume"] = "./" + path
        cfg["textResume"] = "./resume/resume.txt"
        save_config(derived(cfg))
    return {"ok": True, "words": len(text.split()), "name": name}


# ================================================================================================ runs
KINDS = {
    "round": ("Full round: find new jobs, then apply", None),
    "find": ("Find new jobs", [PY, "-u", "_runners/collect_more.py"]),
    "apply": ("Apply to queued jobs", None),
    "inbox": ("Check my inbox", [PY, "-u", "inbox_watch.py"]),
    "handoff": ("Fill CAPTCHA forms for me to submit", [PY, "-u", "gh_filler.py", "--handoff", "10"]),
}


def _alive(pid):
    """Running, not merely a finished process nobody has collected yet (a zombie answers kill(0) too)."""
    try:
        os.kill(pid, 0)
    except (OSError, TypeError):
        return False
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(st) and not st.startswith("Z")


def runs_status():
    runs = load_json(RUNS, {})
    out = []
    for rid, r in sorted(runs.items(), key=lambda x: x[1].get("started", ""), reverse=True)[:30]:
        alive = _alive(r.get("pid"))
        if not alive and (r.get("state") == "running" or "checked" not in r):
            flipped = r.get("state") == "running"
            if flipped:
                r["state"] = "stopped" if r.get("stopping") else "finished"
                r["ended"] = r.get("ended") or datetime.now().strftime("%Y-%m-%d %H:%M")
                last = [e["t"] for e in read_events(r.get("events")) if e]      # when it really ended, not when noticed
                r["t1"] = r.get("t1") or (max(last[-1], time.time() - 60) if last and time.time() - last[-1] < 60 else
                                          last[-1] if last else time.time())
            r["checked"] = True
            r["error"] = _crash(rid, r)
            if r["error"] and r["state"] == "finished" and r.get("kind") != "round":
                r["state"] = "failed"            # a round's other steps may still have done their work: it keeps "finished"
            runs[rid] = r
            save_json(RUNS, runs)
            if flipped:
                label = KINDS.get(r["kind"], (r["kind"],))[0]
                notify("Job pipeline", f"{label} failed: {r['error'][:80]}" if r["state"] == "failed" else f"{label} {r['state']}")
        out.append({"id": rid, **r, "alive": alive, "brief": run_brief(r)})
    return out


def running():
    return [r for r in runs_status() if r["alive"]]


def outside_runs():
    """Pipeline processes working in THIS folder that the dashboard did not start (a scheduled round from
    _runners/start_round.py before it registered itself, a command-line batch). Another copy's are not ours."""
    out = subprocess.run(["pgrep", "-f", r"pipeline_round\.sh|gh_filler\.py|collect_more\.py|collect_external_jobs\.py|inbox_watch\.py"],
                         capture_output=True, text=True).stdout.split()
    mine = {r.get("pid") for r in load_json(RUNS, {}).values() if r.get("state") == "running"}
    busy = []
    for pid in out:
        cwd = subprocess.run(["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"], capture_output=True, text=True).stdout
        cwd = next((l[1:] for l in cwd.splitlines() if l.startswith("n")), "")
        if cwd and os.path.realpath(cwd) == os.path.realpath(ROOT):
            pgid = subprocess.run(["ps", "-o", "pgid=", "-p", pid], capture_output=True, text=True).stdout.strip()
            if not pgid or int(pgid) not in mine:
                busy.append(int(pid))
    return busy


def start_run(kind):
    if kind not in KINDS:
        raise ValueError("unknown run")
    if running():
        raise ValueError("Something is already running. Wait for it to finish, or stop it first.")
    if outside_runs():
        raise ValueError("The pipeline is already working in this folder (a scheduled round or a command-line run). "
                         "Wait for it to finish.")
    cfg = load_config()
    if kind in ("round", "apply", "handoff") and not resume_info(cfg)["exists"]:
        raise ValueError("Upload your résumé in Setup first.")
    if kind in ("apply", "handoff") and not load_json(os.path.join(ROOT, "external_jobs.json"), []):
        raise ValueError("No jobs found yet. Run \"Find new jobs\" (or a full round) first, and let it finish.")
    if kind in ("round", "apply", "handoff"):
        for stop_ in (STOP_FILE, os.path.join(ROOT, "logs", "STOP_ROUND")):   # left by Stop / the loop's tail cut:
            try:                                                              # it would end the new run at once
                os.remove(stop_)
            except OSError:
                pass
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    log = os.path.join("logs", f"{kind}_{stamp}.log")
    limit = str(settings().get("applyLimit") or 60)
    events = os.path.join("logs", f"events_{stamp}.jsonl")
    env = dict(os.environ, JOB_PIPELINE_PY=PY, APPLY_LIMIT=limit, PYTHONUNBUFFERED="1", ROUND_STAMP=stamp,
               JOB_PIPELINE_EVENTS=os.path.join(ROOT, events))
    if kind == "round":
        cmd = ["/bin/bash", "_runners/pipeline_round.sh"]
    elif kind == "apply":
        cmd = [PY, "-u", "gh_filler.py", "--submit", "--limit", limit]
    else:
        cmd = KINDS[kind][1]
    p = subprocess.Popen(["caffeinate", "-i"] + cmd, cwd=ROOT, env=env, stdout=open(os.path.join(ROOT, log), "w"),
                         stderr=subprocess.STDOUT, start_new_session=True)   # its own process group, outlives the page
    threading.Thread(target=p.wait, daemon=True).start()   # collect it when it ends, so it never lingers as "running"
    runs = load_json(RUNS, {})
    runs[stamp] = {"kind": kind, "label": KINDS[kind][0], "pid": p.pid, "log": log, "events": events, "state": "running",
                   "started": datetime.now().strftime("%Y-%m-%d %H:%M"), "t0": time.time(), "limit": int(limit)}
    save_json(RUNS, runs)
    return runs[stamp]


def _group_cmds(pgid):
    out = subprocess.run(["ps", "-axo", "pid=,pgid=,command="], capture_output=True, text=True).stdout
    rows = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[1] == str(pgid):
            rows.append((int(parts[0]), parts[2]))
    return rows


def _last_line(path):
    try:
        lines = [l for l in open(path, encoding="utf-8", errors="replace").read().splitlines()
                 if l.strip() and "Warning" not in l]
        return lines[-1] if lines else ""
    except OSError:
        return ""


STOP_FILE = os.path.join(ROOT, "logs", "STOP_APPLY")   # every apply worker checks it before its next application


def _here(pid):
    out = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], capture_output=True, text=True).stdout
    cwd = next((l[1:] for l in out.splitlines() if l.startswith("n")), "")
    return bool(cwd) and os.path.realpath(cwd) == os.path.realpath(ROOT)


def _lane_cmds():
    """the Ashby worker runs in its own lane (_runners/ashby_lane.sh) and may outlive its round, so it is
    not always in the running round's process group."""
    out = subprocess.run(["pgrep", "-f", r"ashby_lane\.sh|gh_filler\.py --submit .*--ats ashby"],
                         capture_output=True, text=True).stdout.split()
    rows = []
    for pid in out:
        if int(pid) != os.getpid() and _here(pid):
            cmd = subprocess.run(["ps", "-o", "command=", "-p", pid], capture_output=True, text=True).stdout.strip()
            if cmd:
                rows.append((int(pid), cmd))
    return rows


def _round_loop_pid():
    """The back-to-back rounds loop (_runners/round_loop.py), if it is running: Stop must end it too, or it starts
    the next round minutes later."""
    try:
        pid = int(open(os.path.join(ROOT, "logs", "round_loop.pid")).read().strip())
    except (OSError, ValueError):
        return None
    cmd = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
    return pid if "round_loop.py" in cmd and _alive(pid) else None


def stop_run():
    """Stop safely: never in the middle of submitting an application. The rounds loop, the round's runner and any
    job search stop at once; every apply worker ends before its next application.
    with seven workers, the old check (the newest apply log ends on a "pacing" line) stopped ALL workers
    whenever ONE was pausing, so another could be cut off mid-submit; it also missed an Ashby worker that outlived its
    round. Now the stop file (logs/STOP_APPLY, checked by every worker between applications) does the stopping; it
    stays until the next Start, which removes it."""
    runs = load_json(RUNS, {})
    live = [(rid, r) for rid, r in runs.items() if r.get("state") == "running" and _alive(r.get("pid"))]
    lanes, loop = _lane_cmds(), _round_loop_pid()
    if not live and not lanes and not loop:
        return {"ok": True, "message": "Nothing is running."}
    if loop:
        try:
            os.kill(loop, signal.SIGTERM)
        except OSError:
            pass
    os.makedirs(os.path.dirname(STOP_FILE), exist_ok=True)
    open(STOP_FILE, "w").close()
    pgid = None
    if live:
        rid, r = live[0]
        r["stopping"] = True
        runs[rid] = r
        save_json(RUNS, runs)
        pgid = r["pid"]

    def procs():
        return (_group_cmds(pgid) if pgid else []) + _lane_cmds()

    def worker():
        for pid, cmd in procs():                     # runner scripts + job search: stop right away
            if any(k in cmd for k in ("pipeline_round.sh", "ashby_lane.sh", "collect_more.py", "inbox_watch.py")) or \
                    ("gh_filler.py" in cmd and "--handoff" in cmd):    # hand-off: the candidate submits those the candidate
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
        deadline = time.time() + 1800                # apply workers end on their own at their next safe point
        while time.time() < deadline and any("gh_filler.py" in cmd for _, cmd in procs()):
            time.sleep(5)
        for pid, cmd in procs():                     # what is left after 30 min (stuck): the old behaviour
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        if pgid:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                pass

    threading.Thread(target=worker, daemon=True).start()
    return {"ok": True, "message": "Stopping at the next safe point (never in the middle of an application)."}


# ================================================================================================ activity record
# Every run started here writes logs/events_<run>.jsonl (events.py, one JSON line per step). The Activity view reads
# it back: the list of events, the full detail of any one, and progress / time left per stage.
_EV_CACHE = {}
_EV_LOCK = threading.Lock()
HEAVY = {"fields", "queue", "sample", "excerpt", "hits", "warnings", "your_call", "legal_waivers", "steps", "mismatches",
         "fill_errors", "needs_you", "unanswered_required", "blockers"}
QUIET = {"boards_progress", "apply_open", "pacing"}          # progress ticks: feed the bars, not the list
STEP_LABEL = {"queued": "Apply to jobs already found", "new": "Apply to the new finds", "": "Apply"}
PER_APPLICATION = 100.0          # seconds per application (form + pacing) when no run has measured any yet


def typical_application_seconds():
    """Seconds one application takes, form + pacing, from the last 40 recorded applications (median) — so a fresh
    apply step's time left starts from reality (it assumed 100 s, the day's average was ~340 s)."""
    secs = []
    for f in sorted(glob.glob(os.path.join(LOGS, "events_*.jsonl")))[-8:]:
        for e in read_events(os.path.relpath(f, ROOT)):
            if e and e.get("kind") == "application" and e.get("seconds"):
                secs.append(float(e["seconds"]))
    if not secs:
        return PER_APPLICATION
    secs = sorted(secs[-40:])
    return secs[len(secs) // 2] + 45.0          # + the pacing pause between applications (~35-55 s)


def read_events(path):
    """The run's events, read incrementally (only the bytes added since the last call). A line still being written
    is left for the next call; a damaged line keeps its slot (None) so event numbers stay stable."""
    if not path:
        return []
    path = os.path.join(ROOT, path)
    with _EV_LOCK:
        off, evs = _EV_CACHE.get(path, (0, []))
        try:
            size = os.path.getsize(path)
        except OSError:
            return []
        if size < off:                                # replaced: read it again from the start
            off, evs = 0, []
        if size > off:
            with open(path, "rb") as f:
                f.seek(off)
                chunk = f.read(size - off)
            cut = chunk.rfind(b"\n") + 1
            for line in chunk[:cut].splitlines():
                try:
                    evs.append(json.loads(line))
                except ValueError:
                    evs.append(None)
            off += cut
            _EV_CACHE[path] = (off, evs)
        return evs


def _run(rid):
    runs = load_json(RUNS, {})
    if not rid and runs:
        rid = max(runs, key=lambda k: runs[k].get("started", ""))
    if rid not in runs:
        raise ValueError("unknown run")
    r = runs[rid]
    r.setdefault("t0", datetime.strptime(rid, "%Y-%m-%d_%H%M%S").timestamp())
    return rid, r


def _why(e):
    if e.get("outcome") == "submitted":
        return e.get("submit_detail") or "sent"
    for txt in ([e.get("paused"), e.get("skipped")]
                + [f"needs your answer: {q}" for q in e.get("needs_you") or []]
                + [f"required, unanswered: {q}" for q in e.get("unanswered_required") or []]
                + [f"{b['q']}: {b['problem']}" for b in e.get("blockers") or []]
                + [f"could not fill {x['q']}: {x['error']}" for x in e.get("fill_errors") or []]
                + [f"{m['q']} did not take the answer" for m in e.get("mismatches") or []]
                + [e.get("submit_detail")]):
        if txt:
            return txt[:240]
    return ""


def compact(i, e):
    c = {"i": i}
    for k, v in e.items():
        if k in HEAVY:
            c[k + "_n"] = len(v) if hasattr(v, "__len__") else 0
        elif isinstance(v, str) and len(v) > 400:
            c[k] = v[:400] + "…"
        else:
            c[k] = v
    if e.get("kind") == "application":
        c["why"] = _why(e)
    return c


def _stage(key, label, unit, total, done, start, end, finished, alive, now, per=None, note=""):
    if finished:
        st = "done"
    elif start is None:
        st = "pending" if alive else "stopped"
        note = note if alive else "did not start"
    else:
        st = "running" if alive else "stopped"
    elapsed = max(0.0, ((end if finished and end else now) - start)) if start is not None else 0.0
    eta = None
    if st == "running" and total:
        per = (elapsed / done) if done else per
        if per:
            eta = per * max(0, total - done)
    pct = 100 if st == "done" else (min(99, int(100 * done / total)) if total else None)
    return {"key": key, "label": label, "unit": unit, "total": total, "done": done, "state": st, "pct": pct,
            "elapsed": round(elapsed), "eta": None if eta is None else round(eta), "note": note}


def _find_stages(E, alive, now, cut_off):
    """Search job sites -> remote feeds -> company boards -> AI fit check (one after the other)."""
    plan = next((e for e in E if e["kind"] == "find_plan"), None)
    done_ev = next((e for e in E if e["kind"] == "find_done"), None)
    if not plan:
        return [_stage("find", "Find new jobs", "", None, 0, None, None, False, alive, now, note="starting up")]
    srch = [e for e in E if e["kind"] == "search" and e.get("term") != "(feed)"]
    feeds = [e for e in E if e["kind"] == "search" and e.get("term") == "(feed)"]
    boards = [e for e in E if e["kind"] == "boards"]
    ticks = [e for e in E if e["kind"] == "boards_progress"]
    filt = next((e for e in E if e["kind"] == "filter"), None)
    fits = [e for e in E if e["kind"] == "fit"]
    later = lambda *evs: bool(done_ev) or any(evs)        # a later stage has begun: this one is over
    live = alive and not cut_off                          # cut off (stopped / crashed): unfinished stages say so
    out, t = [], plan["t"]
    if plan.get("searches"):
        fin = len(srch) >= plan["searches"] or later(feeds, boards, ticks, filt)
        end = srch[-1]["t"] if srch else t
        out.append(_stage("sites", "Search job sites", "searches", plan["searches"], len(srch), t, end, fin, live, now))
        t = end if fin else t
    if plan.get("api"):
        fin = len(feeds) >= len(plan["api"]) or later(boards, ticks, filt)
        st_ = t if (feeds or len(srch) >= plan.get("searches", 0)) else None
        end = feeds[-1]["t"] if feeds else t
        out.append(_stage("feeds", "Read job feeds", "feeds", len(plan["api"]), len(feeds), st_, end, fin, live, now))
        t = end if fin else t
    ats_plan = dict(plan.get("ats") or {})          # + boards discovered this round (scanned this round too)
    for e in E:
        if e["kind"] == "boards_added":
            for p_, n_ in (e.get("by_platform") or {}).items():
                ats_plan[p_] = ats_plan.get(p_, 0) + n_
    ats_total = sum(ats_plan.values())
    if ats_total:
        fin_src = {e["source"] for e in boards}
        done_n = sum(ats_plan.get(s, 0) for s in fin_src)
        cur = [e for e in ticks if e["source"] not in fin_src]
        if cur:
            done_n += cur[-1]["done"]
        fin = len(fin_src) >= len([s for s, n_ in ats_plan.items() if n_ or s in fin_src]) or later(filt)
        started = boards or ticks
        st_ = t if started else None
        end = (boards[-1]["t"] if boards else t)
        out.append(_stage("boards", "Scan company job boards", "boards", ats_total, done_n, st_, end, fin, live, now,
                          per=0.08,
                          note=(f"{sum(e.get('roles', 0) for e in boards) + (cur[-1].get('roles', 0) if cur else 0)} matching roles"
                                + ("" if fin else " so far")) if started else ""))
        t = end if fin else t
    if filt and not filt.get("ai"):
        out.append(_stage("ai", "AI fit check", "jobs", filt.get("candidates") or 0, filt.get("candidates") or 0,
                          filt["t"], filt["t"], True, alive, now, note="AI check is off: every new job kept"))
    else:
        total = filt.get("candidates") if filt else None
        out.append(_stage("ai", "AI fit check", "jobs", total, len(fits), filt["t"] if filt else None,
                          done_ev["t"] if done_ev else (fits[-1]["t"] if fits else None), bool(done_ev),
                          live, now, per=0.3,
                          note="" if filt else "starts when the search is done"))
    return out


def _apply_stages(E, alive, now, kind):
    starts = [e for e in E if e["kind"] == "apply_start"]
    out = []
    for s in starts:
        mine = [e for e in E if e.get("pid") == s["pid"] and e["t"] >= s["t"]]
        apps = [e for e in mine if e["kind"] == "application"]
        skips = [e for e in mine if e["kind"] == "apply_skip"]
        fin = next((e for e in mine if e["kind"] == "apply_done"), None)
        remaining = max(0, min(s["target"] - len(apps), s["companies"] - len(apps) - len(skips)))
        total = len(apps) + remaining if not fin else len(apps)
        last = mine[-1]
        note = ""
        if not fin and alive:
            if last["kind"] == "apply_open":
                note = f"filling the form: {last.get('company') or 'next company'}"
            elif last["kind"] == "pacing":
                left = round(last["seconds"] - (now - last["t"]))
                note = f"waiting {left}s before the next application" if left > 0 else "opening the next form"
        sent = sum(1 for e in apps if e.get("outcome") == "submitted")
        note = note or (f"{sent} sent of {len(apps)} tried" if apps else "")
        superseded = any(x["t"] > s["t"] for x in starts)    # the next apply step began: this one has ended
        stg = _stage("apply:" + s.get("step", ""), STEP_LABEL.get(s.get("step", ""), "Apply"), "applications",
                     total, len(apps), s["t"], fin["t"] if fin else last["t"], bool(fin), alive and not superseded, now,
                     per=typical_application_seconds(), note=note)
        stg["pool"] = s["companies"]
        out.append(stg)
    steps = {s.get("step", "") for s in starts}
    if kind == "round":
        for step in ("queued", "new"):
            if step not in steps:
                out.append(_stage("apply:" + step, STEP_LABEL[step], "applications", None, 0, None, None, False, alive,
                                  now, note="starts when the search is done" if step == "new" else "starting up"))
    elif kind == "apply" and not starts:
        out.append(_stage("apply:", "Apply", "applications", None, 0, None, None, False, alive, now, note="starting up"))
    return out


def _eta(stages, kind):
    """Time left for the whole run (None = not known yet) and whether that is only a lower bound."""
    def rem(st):
        if st["state"] in ("done", "stopped"):
            return 0, False
        return (st["eta"] or 0), st["eta"] is None
    find = [s for s in stages if not s["key"].startswith("apply")]
    queued = [s for s in stages if s["key"] in ("apply:queued", "apply:")]
    new = [s for s in stages if s["key"] == "apply:new"]
    f_left, f_unknown = sum(rem(s)[0] for s in find), any(rem(s)[1] for s in find)
    q_left, q_unknown = sum(rem(s)[0] for s in queued), any(rem(s)[1] for s in queued)
    n_left, n_unknown = sum(rem(s)[0] for s in new), any(rem(s)[1] for s in new)
    if kind == "find":
        return f_left, f_unknown
    if kind == "apply":
        return q_left, q_unknown
    return max(f_left, q_left) + n_left, f_unknown or q_unknown or n_unknown


def run_brief(r):
    E = [e for e in read_events(r.get("events")) if e]
    if not E:
        return {}
    apps = [e for e in E if e["kind"] == "application"]
    fits = [e for e in E if e["kind"] == "fit"]
    filt = next((e for e in E if e["kind"] == "filter"), None)
    done = next((e for e in E if e["kind"] == "find_done"), None)
    return {"searches": sum(1 for e in E if e["kind"] == "search") + sum(1 for e in E if e["kind"] == "boards"),
            "found": sum(e.get("results", 0) for e in E if e["kind"] == "search") + sum(e.get("roles", 0) for e in E if e["kind"] == "boards"),
            "new": filt.get("candidates") if filt else None,
            "ai_apply": sum(1 for e in fits if e.get("verdict") == "APPLY"),
            "ai_skip": sum(1 for e in fits if e.get("verdict") == "SKIP"),
            "kept": (done.get("stats") or {}).get("kept") if done else None,
            "tried": len(apps), "sent": sum(1 for e in apps if e.get("outcome") == "submitted"),
            "held": sum(1 for e in apps if e.get("outcome") == "deferred"),
            "other": sum(1 for e in apps if e.get("outcome") not in ("submitted", "deferred")),
            "closed": sum(1 for e in E if e["kind"] == "apply_skip"),
            "problems": sum(1 for e in E if e.get("error") or e.get("problem")),
            "cost": round(sum(e.get("cost") or 0 for e in apps), 3)}


def activity(rid, since=0):
    if rid and rid[:2] in ("h:", "a:"):
        return old_run(rid)                           # an older run: numbers + log, no step record
    rid, r = _run(rid)
    if r.get("state") == "running" and not _alive(r.get("pid")):
        runs_status()                                 # it ended: record finished / failed now, not when a page polls
        rid, r = _run(rid)
    alive = r.get("state") == "running" and _alive(r.get("pid"))
    evs = read_events(r.get("events"))
    E = [e for e in evs if e]
    now = time.time()
    end = None if alive else (r.get("t1") or (E[-1]["t"] if E else r["t0"]))
    stages = []
    if not r.get("events"):
        pass                                          # older runs, inbox checks: no step record, the log only
    elif r["kind"] in ("find", "round"):
        cut = (not alive) or any(e["kind"] == "apply_start" and e.get("step") == "new" for e in E)
        stages += _find_stages(E, alive, now, cut and not any(e["kind"] == "find_done" for e in E))
    if r.get("events") and r["kind"] in ("apply", "round"):
        stages += _apply_stages(E, alive, now, r["kind"])
    left, partial = _eta(stages, r["kind"]) if stages else (None, True)
    elapsed = (end or now) - r["t0"]
    overall = None
    if not alive:
        overall = 100 if r.get("state") == "finished" else None
    elif stages and left is not None and not partial:
        overall = min(99, int(100 * elapsed / (elapsed + left))) if elapsed + left > 0 else None
    brief = run_brief(r)
    if not brief.get("tried"):                        # no step record (e.g. a round registered mid-way): count from the audit
        ids = set((all_runs_index().get(rid) or {}).get("run_ids") or [])
        c = Counter(x["_status"] for x in audit_rows() if x.get("run_id") in ids)
        if c:
            brief.update(tried=sum(c.values()), sent=c["sent"], held=c["held"], failed=c["failed"])
    return {"run": {"id": rid, "kind": r["kind"], "label": r.get("label"), "state": "running" if alive else r.get("state"),
                    "stopping": bool(r.get("stopping")), "started": r.get("started"), "elapsed": round(elapsed),
                    "error": r.get("error") or "",
                    "has_events": bool(r.get("events"))},
            "stages": stages, "eta": None if (not alive or (partial and not left)) else round(left),
            "eta_partial": partial, "overall": overall, "brief": brief,
            "events": [compact(i, e) for i, e in enumerate(evs) if i >= since and e and e["kind"] not in QUIET],
            "next": len(evs)}


def event_detail(rid, i):
    rid, r = _run(rid)
    evs = read_events(r.get("events"))
    if not 0 <= i < len(evs) or not evs[i]:
        raise ValueError("no such event")
    return {"i": i, **evs[i]}


def _crash(rid, r):
    """The error a run (or one of a round's steps) died of: its log ends in a Python traceback. '' if none."""
    for _, f in _run_files(rid, r):
        try:
            with open(os.path.join(ROOT, f), "rb") as fh:
                fh.seek(max(0, os.path.getsize(os.path.join(ROOT, f)) - 6000))
                tail = fh.read().decode("utf-8", "replace")
        except (OSError, TypeError):
            continue
        if "Traceback (most recent call last)" in tail:
            lines = [l.strip() for l in tail.split("Traceback (most recent call last)")[-1].splitlines() if l.strip()]
            return (lines[-1] if lines else "crashed")[:300]
    return ""


def _run_files(rid, r):
    files = [("Run", r.get("log"))]
    if r.get("kind") == "round":                     # the round's steps write their own logs, named by its stamp
        pre = rid[:15]                               # minute stamp: older rounds named them by the minute
        for title, pat in (("Find new jobs", f"collect_{pre}*.log"), ("Apply to jobs already found", f"apply_{pre}*_1.log"),
                           ("Apply to the new finds", f"apply_{pre}*_2.log")):
            m = sorted(glob.glob(os.path.join(ROOT, "logs", pat)))
            if m:
                files.append((title, os.path.relpath(m[-1], ROOT)))
    return files


def run_log(rid, n=1500):
    if rid and rid[:2] in ("h:", "a:"):
        files = (all_runs_index().get(rid) or {}).get("files", [])
    else:
        rid, r = _run(rid)
        files = _run_files(rid, r)
    out = []
    for title, f in files:
        try:
            lines = [l for l in open(os.path.join(ROOT, f), encoding="utf-8", errors="replace").read().splitlines()
                     if l.strip() and "Warning" not in l and "warnings.warn" not in l]
        except (OSError, TypeError):
            continue
        if lines or title == "Run":
            out.append({"title": title, "file": f, "lines": lines[-n:], "cut": max(0, len(lines) - n)})
    return {"sections": out}


# ================================================================================================ every job, by status
BUCKETS = [("collected", "Collected"), ("active", "Active — ready to apply"), ("sent", "Sent"),
           ("draft", "Draft — waiting on you"), ("failed", "Failed"), ("paused", "Paused"), ("skipped", "Skipped"),
           ("other", "Not applied automatically")]


def job_board(sent_apps):
    """Each job found (external_jobs.json) in exactly ONE status, with the reason — the same tests the next apply run
    makes (gh_filler.candidate_pool), so "Active" is what it will work through."""
    import gh_filler as gf
    import gh_fastpath as g
    import prefs
    cfg = load_config()
    store = load_json(os.path.join(ROOT, "external_jobs.json"), [])
    applied = set(load_json(os.path.join(ROOT, "applied_jobs.json"), []))
    na = load_json(os.path.join(ROOT, "not_applied_jobs.json"), {})
    na = na if isinstance(na, dict) else {r.get("external_apply_url"): r for r in na}
    loc_ok = lambda t: prefs.location_ok(cfg, t)
    platforms = set(gf.DEFAULT_ATS.split(","))
    india_only, excluded = bool(cfg.get("onlyRolesOpenToIndia")), gf._excluded_companies(cfg)
    pool = {j.get("external_apply_url") for j in gf.candidate_pool(
        store, applied, na, platforms, india_only=india_only, excluded=excluded,
        hold_on_questions=not cfg.get("assumeWhenClose"), max_years=cfg.get("maxRequiredYears"), loc_ok=loc_ok)}
    capped = {(r.get("company") or "").lower() for r in na.values() if gf._COMPANY_CAP.search(r.get("reason") or "")}

    def why_not(j, u):                    # candidate_pool's tests, in its order, named
        co, ti = (j.get("company") or "").lower(), j.get("title") or ""
        if co in gf._SKIP_CO | capped:
            return "the company limits applications (or is on the skip list)"
        if not loc_ok(j.get("location") or ""):
            return f"location does not match your preferences ({(j.get('location') or 'none given')[:60]})"
        if (not gf._CORE.search(ti) or gf._NON_IC.search(ti) or gf._NOT_A_JOB.search(ti) or gf._TOO_JUNIOR.search(ti)):
            return "title is outside the roles the apply step takes"
        if india_only and g.india_open_role(j.get("location"), ti) is False:
            return "not open to candidates in India"
        if gf.is_excluded(u, j.get("company"), excluded):
            return "a company you excluded"
        if cfg.get("maxRequiredYears") is not None and gf.too_senior(ti, j.get("description"), cfg.get("maxRequiredYears")):
            return "asks for more experience than you set"
        plat = g.platform_of(u, j.get("company"))
        return f"its form is on {plat} — the pipeline does not fill that one" if plat else \
            "its form is on a site the pipeline cannot fill (apply by hand)"

    sent_by_url = {a["url"]: a for a in sent_apps}
    rows, seen = [], set()
    for a in sent_apps:
        seen.add(a["url"])
        rows.append({"bucket": "sent", "company": a["company"], "title": a["title"], "url": a["url"], "date": a["date"],
                     "status": a.get("status") or "sent", "why": "", "source": a.get("source", "")})
    for j in store:
        u = j.get("external_apply_url") or ""
        if not u or u in seen:
            continue
        seen.add(u)
        r = na.get(u) or {}
        out, reason = r.get("outcome"), (r.get("reason") or "").replace("fast-path ", "").replace("fast-path: ", "")
        wait = bool(r.get("waiting_on")) or any(k in reason.lower() for k in ("captcha", "hand-off"))
        if u in applied:
            b, why = "sent", ""
        elif out == "paused":
            b, why = "paused", reason
        elif out == "skipped":
            b, why = "skipped", reason
        elif out == "deferred" and (wait or "not safe" in reason.lower()) and u not in pool:
            b, why = "draft", reason             # held: re-tried by itself once the candidate's answers / settings / the code change
        elif u in pool:
            b, why = "active", (f"retry — last try: {reason}" if out else "")
        elif out in ("deferred", "dead", "parked"):
            b, why = "failed", reason
        else:
            b, why = "other", why_not(j, u)
        rows.append({"bucket": b, "company": (j.get("company") or "")[:60], "title": (j.get("title") or "")[:90], "url": u[:300],
                     "date": str(r.get("last_attempt") or j.get("date_posted") or "")[:10], "status": b, "why": why[:240],
                     "source": j.get("source") or "", "location": (j.get("location") or "")[:60]})
    counts = Counter(r["bucket"] for r in rows)
    counts["collected"] = len(store)
    return {"buckets": [{"key": k, "label": l, "n": counts.get(k, 0)} for k, l in BUCKETS], "jobs": rows}


# ================================================================================================ history
# Every application attempt ever made (apply_audit.csv, one row per attempt, newest first) with its status, and every
# run: the ones this dashboard started or a schedule registered, plus older batches rebuilt from logs/ and the audit.
AUDIT = os.path.join(ROOT, "apply_audit.csv")
_CACHE = {}
H_STATUS = [("all", "All"), ("progress", "In progress"), ("sent", "Sent"), ("held", "Held for you"), ("failed", "Failed"),
            ("paused", "Paused"), ("skipped", "Skipped"), ("test", "Test fill")]
_LOG_NAME = re.compile(r"^(collect|apply)_(\d{4}-\d\d-\d\d(?:_\d{4,6})?[a-z]?)(?:_(\d))?\.log$")


def _cached(key, path, build):
    """build(path) again only when the file changed."""
    try:
        st = os.stat(path)
    except OSError:
        return build(None)
    sig = (st.st_size, st.st_mtime)
    hit = _CACHE.get(key)
    if not hit or hit[0] != sig:
        hit = (sig, build(path))
        _CACHE[key] = hit
    return hit[1]


def _h_status(r):
    o, why = r.get("outcome"), (r.get("reason") or "").lower()
    if o in ("submitted", "duplicate"):
        return "sent"
    if o in ("paused", "skipped"):
        return o
    if o == "filled":
        return "test"
    if o == "deferred" and "not safe" in why:
        return "held"                    # the safety gate stopped it: a question for you, or an answer that did not land
    return "failed"                      # submit errors / no confirmation / CAPTCHA / browser errors / crashes


def audit_rows():
    def build(path):
        if not path:
            return []
        with open(path, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        for i, r in enumerate(rows):
            r["_id"], r["_status"] = i, _h_status(r)
        return rows
    return _cached("audit", AUDIT, build)


def _store_titles():
    return _cached("store", os.path.join(ROOT, "external_jobs.json"),
                   lambda p: {j.get("external_apply_url"): j for j in (load_json(p, []) if p else [])})


def _short_reason(r):
    why = " ".join((r.get("reason") or "").split())
    return re.sub(r"^fast-path:? ?", "", why)[:220]


def _row(r):
    return {"id": r["_id"], "company": r.get("company") or "", "title": r.get("title") or "", "ts": r.get("timestamp") or "",
            "status": r["_status"], "outcome": r.get("outcome"), "run_id": r.get("run_id") or "", "ats": r.get("ats") or "",
            "why": "" if r["_status"] == "sent" else _short_reason(r), "url": r.get("url") or ""}


def _live_rows():
    """The application being filled right now, in a run that keeps the step record."""
    out, store = [], None
    for rid, r in load_json(RUNS, {}).items():
        if r.get("state") != "running" or not r.get("events") or not _alive(r.get("pid")):
            continue
        last = {}
        for e in read_events(r["events"]):
            if e and e.get("kind") in ("apply_open", "application", "apply_skip", "apply_done"):
                last[e.get("pid")] = e
        for e in last.values():
            if e["kind"] == "apply_open":
                store = store if store is not None else _store_titles()
                j = store.get(e.get("url")) or {}
                out.append({"id": f"live:{rid}", "company": e.get("company") or j.get("company") or "", "title": j.get("title") or "",
                            "ts": datetime.fromtimestamp(e["t"]).strftime("%Y-%m-%d %H:%M:%S"), "status": "progress",
                            "outcome": "", "run_id": "", "ats": e.get("platform") or "", "why": "filling the form now",
                            "url": e.get("url") or "", "run": rid})
    return out


def history(q):
    text = (q.get("q") or "").strip().lower()
    d_from, d_to, run = q.get("from") or "", q.get("to") or "", q.get("run") or ""
    status = q.get("status") or "all"
    page, per = max(1, int(q.get("page") or 1)), min(100, max(5, int(q.get("per") or 25)))
    run_ids = set(_run_ids(run)) if run else None
    rows = _live_rows() + [_row(r) for r in reversed(audit_rows())]

    def keep(x):
        if run_ids is not None and x["run_id"] not in run_ids and x.get("run") != run:
            return False
        day = x["ts"][:10]
        if (d_from and day < d_from) or (d_to and day > d_to):
            return False
        return not text or text in f"{x['company']} {x['title']} {x['why']}".lower()
    rows = [x for x in rows if keep(x)]
    counts = Counter(x["status"] for x in rows)
    counts["all"] = len(rows)
    if status != "all":
        rows = [x for x in rows if x["status"] == status]
    pages = max(1, -(-len(rows) // per))
    page = min(page, pages)
    return {"counts": [{"key": k, "label": l, "n": counts.get(k, 0)} for k, l in H_STATUS], "total": len(rows),
            "page": page, "pages": pages, "per": per, "rows": rows[(page - 1) * per: page * per]}


def _apply_log_index():
    """run id -> {file, blocks}: each '[n] Company — Title' block of every apply log still on disk."""
    idx = {}
    for f in sorted(glob.glob(os.path.join(LOGS, "apply_*.log"))):
        def build(path):
            if not path:
                return None
            lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
            m = next((re.search(r"\| run (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", l) for l in lines[:5] if "| run " in l), None)
            if not m:
                return None
            blocks, cur = [], None
            for line in lines:
                b = re.match(r"^\[(\d+)\] (.*?) — (.*)$", line)
                if b:
                    cur = {"company": b.group(2), "title": b.group(3), "lines": [line]}
                    blocks.append(cur)
                elif cur is not None:
                    if re.match(r"^\s*skip |^\d+ submitted of|^fast-path ", line):
                        cur = None
                    elif "Warning" not in line and "warnings.warn" not in line:
                        cur["lines"].append(line)
            return {"run_id": m.group(1), "file": os.path.relpath(path, ROOT), "blocks": blocks}
        got = _cached("log:" + f, f, build)
        if got:
            idx[got["run_id"]] = got
    return idx


def _log_block(r):
    got = _apply_log_index().get(r.get("run_id") or "")
    if not got:
        return None, None
    t = (r.get("title") or "")[:50].strip().lower()
    for b in got["blocks"]:
        if b["title"][:50].strip().lower() == t:
            return got["file"], [l for l in b["lines"] if l.strip()]
    return got["file"], None


def _event_for(r):
    """The full form record of this attempt, when it ran in a run that kept the step record."""
    try:
        ts = datetime.strptime(r.get("timestamp") or "", "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return None
    for f in glob.glob(os.path.join(LOGS, "events_*.jsonl")):
        for e in read_events(os.path.relpath(f, ROOT)):
            if (e and e.get("kind") == "application" and e.get("url") == r.get("url")
                    and (e.get("run_id") == r.get("run_id") or abs(e["t"] - ts) < 900)):
                return e
    return None


def history_item(item_id):
    if str(item_id).startswith("live:"):
        rid = item_id.split(":", 1)[1]
        return {"live": True, "run": rid}
    rows = audit_rows()
    i = int(item_id)
    if not 0 <= i < len(rows):
        raise ValueError("no such application")
    r = rows[i]
    log_file, block = _log_block(r)
    applied = set(load_json(os.path.join(ROOT, "applied_jobs.json"), []))
    na = load_json(os.path.join(ROOT, "not_applied_jobs.json"), [])     # stored as a list of records
    na = na if isinstance(na, dict) else {x.get("external_apply_url"): x for x in na}
    later = [x for x in rows[i + 1:] if x.get("url") == r.get("url")]
    if r["_status"] == "sent":
        now = ""
    elif r.get("url") in applied:
        sent = next((x for x in later if x["_status"] == "sent"), None)
        now = f"Sent later{' on ' + sent['timestamp'][:16] if sent else ''}."
    elif later:
        now = f"Tried again {len(later)} more time(s); last: {later[-1]['_status']} on {later[-1]['timestamp'][:16]}."
    elif r.get("url") in na:
        rec = na[r["url"]]
        wait = rec.get("waiting_on") or []
        now = f"Not sent yet{' — waiting on ' + str(len(wait)) + ' answer(s) from you (Questions tab)' if wait else ''}."
    else:
        now = ""
    run = next((rid for rid, x in all_runs_index().items() if r.get("run_id") in x.get("run_ids", [])), None)
    return {"row": {**_row(r), "reason": (r.get("reason") or "").strip(), "model": r.get("model") or "",
                    "steps": r.get("steps") or "", "cost": r.get("cost_usd") or "", "mode": r.get("mode") or ""},
            "event": _event_for(r), "log_file": log_file, "log": block, "now": now, "run": run}


# ---- runs, old and new
def _stamp_time(s):
    s = re.sub(r"[a-z]$", "", s)                     # apply_b.log
    fmt = {17: "%Y-%m-%d_%H%M%S", 15: "%Y-%m-%d_%H%M", 10: "%Y-%m-%d"}.get(len(s))
    try:
        return datetime.strptime(s, fmt) if fmt else None
    except ValueError:
        return None


def _collect_stats(path):
    def build(p):
        if not p:
            return {}
        tail = open(p, encoding="utf-8", errors="replace").read()[-4000:]
        m = re.search(r"STATS: (\{.*\})", tail)
        try:
            return ast.literal_eval(m.group(1)) if m else {}
        except (ValueError, SyntaxError):
            return {}
    return _cached("stats:" + path, path, build)


def all_runs_index():
    """id -> run: the dashboard's own (and registered scheduled) runs, then older ones rebuilt from logs/ (a round =
    collect_<S>.log + apply_<S>_1/_2.log) and, for batches whose log is gone, from the audit's run ids."""
    out = {}
    dash = load_json(RUNS, {})
    by_run_id = Counter()
    rows = audit_rows()
    for r in rows:
        by_run_id[r.get("run_id") or ""] += 1
    idx = _apply_log_index()
    file_run = {v["file"]: k for k, v in idx.items()}
    claimed_files, claimed_ids = set(), set()
    for rid, r in dash.items():
        files = [f for _, f in _run_files(rid, r) if f]
        claimed_files |= set(files)
        ids = [file_run[f] for f in files if f in file_run]
        claimed_ids |= set(ids)
        out[rid] = {"id": rid, "kind": r.get("kind"), "label": r.get("label"), "started": r.get("started"),
                    "state": r.get("state"), "run_ids": ids, "own": True}
    groups = {}
    for f in os.listdir(LOGS) if os.path.isdir(LOGS) else []:
        m = _LOG_NAME.match(f)
        if m and os.path.join("logs", f) not in claimed_files:
            groups.setdefault(m.group(2), []).append((m.group(1), m.group(3), os.path.join("logs", f)))
    for stamp, files in groups.items():
        kinds = {k for k, _, _ in files}
        kind = "round" if kinds == {"collect", "apply"} or any(n for _, n, _ in files) else kinds.pop()
        label = {"round": "Full round", "collect": "Find new jobs", "apply": "Apply batch"}[kind]
        kind = "find" if kind == "collect" else kind
        t = _stamp_time(stamp)
        ids = [file_run[f] for _, _, f in files if f in file_run]
        claimed_ids |= set(ids)
        order = {"collect": 0, "apply": 1}
        out["h:" + stamp] = {"id": "h:" + stamp, "kind": kind, "label": label, "started": t.strftime("%Y-%m-%d %H:%M") if t else stamp,
                             "state": "finished", "run_ids": ids, "own": False,
                             "files": [(("Find new jobs" if k == "collect" else f"Apply step {n}" if n else "Apply"), f)
                                       for k, n, f in sorted(files, key=lambda x: (order[x[0]], x[1] or ""))]}
    for run_id, n in by_run_id.items():
        if run_id and run_id not in claimed_ids:
            out["a:" + run_id] = {"id": "a:" + run_id, "kind": "apply", "label": "Apply batch", "started": run_id[:16],
                                  "state": "finished", "run_ids": [run_id], "own": False, "files": []}
    return out


def _run_ids(run_key):
    r = all_runs_index().get(run_key)
    return r["run_ids"] if r else []


def all_runs():
    """Newest first, with a one-line summary each."""
    status = {r["id"]: r for r in runs_status()}
    rows = audit_rows()
    per = {}
    for r in rows:
        per.setdefault(r.get("run_id") or "", Counter())[r["_status"]] += 1
    out = []
    for rid, r in all_runs_index().items():
        if r["own"] and rid in status:
            s = status[rid]
            item = {"id": rid, "kind": s["kind"], "label": s["label"], "started": s["started"], "state": s["state"],
                    "alive": s["alive"], "stopping": bool(s.get("stopping")), "brief": dict(s.get("brief") or {})}
        else:
            item = {**{k: r[k] for k in ("id", "kind", "label", "started", "state")}, "alive": False, "stopping": False, "brief": {}}
        c = Counter()
        for i in r["run_ids"]:
            c.update(per.get(i, Counter()))
        if c and not item["brief"].get("tried"):
            item["brief"].update(tried=sum(c.values()), sent=c["sent"], held=c["held"], failed=c["failed"])
        out.append(item)
    return sorted(out, key=lambda x: x["started"] or "", reverse=True)


def old_run(rid):
    """Detail of a run rebuilt from logs / the audit (no step record): its numbers; the log comes from run_log."""
    r = all_runs_index().get(rid)
    if not r:
        raise ValueError("unknown run")
    c = Counter()
    cost = 0.0
    for x in audit_rows():
        if x.get("run_id") in r["run_ids"]:
            c[x["_status"]] += 1
            try:
                cost += float(x.get("cost_usd") or 0)
            except ValueError:
                pass
    stats = {}
    for title, f in r.get("files", []):
        if title == "Find new jobs":
            stats = _collect_stats(os.path.join(ROOT, f))
    brief = {"tried": sum(c.values()), "sent": c["sent"], "held": c["held"], "failed": c["failed"],
             "paused": c["paused"], "skipped": c["skipped"], "cost": round(cost, 3)}
    if stats:
        brief.update(found=stats.get("raw"), kept=stats.get("kept"), ai_skip=stats.get("ai_skipped"))
    return {"run": {"id": rid, "kind": r["kind"], "label": r["label"], "state": "finished", "stopping": False,
                    "started": r["started"], "elapsed": None, "has_events": False, "error": "", "old": True,
                    "run_ids": r["run_ids"], "logs": len(r.get("files", []))},
            "stages": [], "eta": None, "eta_partial": False, "overall": None, "brief": brief, "events": [], "next": 0}


# ================================================================================================ data views
def overview():
    import dashboard as d
    snap = d.build()
    snap["board"] = job_board(snap.get("apps") or [])
    return snap


def save_answer(qid, answer):
    import dashboard as d
    q = load_json(os.path.join(ROOT, "questions_for_you.json"), {})
    known = load_json(os.path.join(ROOT, "candidate_answers.json"), {})
    key = next((k for k in q if d.qid(k) == qid), None) or next((k for k in known if d.qid(k) == qid), None)
    if not key:
        raise ValueError("That question is no longer in the list.")
    known[key] = {"question": (q.get(key) or known.get(key) or {}).get("question") or key, "answer": answer,
                  "source": f"dashboard {datetime.now().strftime('%Y-%m-%d')}"}
    if key in q:
        q[key]["answer"] = answer
    save_json(os.path.join(ROOT, "candidate_answers.json"), known)
    save_json(os.path.join(ROOT, "questions_for_you.json"), q)
    return {"ok": True}


def mark_done(ids):
    import dashboard as d
    acts = load_json(os.path.join(ROOT, "inbox_actions.json"), {})
    by = {d.aid(m): m for m in acts}
    for i in ids:
        if i in by:
            acts[by[i]]["done"] = True
    save_json(os.path.join(ROOT, "inbox_actions.json"), acts)
    return {"ok": True}


def test_gmail():
    import imaplib
    cfg = load_config()
    try:
        m = imaplib.IMAP4_SSL(cfg.get("emailImapHost") or "imap.gmail.com")
        m.login(cfg.get("emailAddress") or cfg.get("email"), str(cfg.get("emailAppPassword") or ""))
        m.logout()
        return {"ok": True, "message": "Gmail connected."}
    except Exception as e:
        return {"ok": False, "message": f"Gmail did not accept the address and app password ({str(e)[:120]})."}


def test_ai():
    cfg = load_config()
    out = []
    try:
        import anthropic
        anthropic.Anthropic(api_key=cfg.get("anthropicApiKey")).models.list(limit=1)
        out.append("Anthropic key works")
    except Exception as e:
        out.append(f"Anthropic key failed ({str(e)[:80]})")
    try:
        from openai import OpenAI
        OpenAI(api_key=cfg.get("openaiApiKey")).models.list()
        out.append("OpenAI key works")
    except Exception as e:
        out.append(f"OpenAI key failed ({str(e)[:80]})")
    return {"ok": all("works" in x for x in out), "message": "; ".join(out)}


# ================================================================================================ autostart + schedule
PLIST = os.path.expanduser("~/Library/LaunchAgents/com.jobpipeline.dashboard.plist")


def set_autostart(on):
    if on:
        os.makedirs(os.path.dirname(PLIST), exist_ok=True)
        open(PLIST, "w").write(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.jobpipeline.dashboard</string>
  <key>ProgramArguments</key><array><string>{PY}</string><string>{os.path.join(APP, 'server.py')}</string><string>--no-browser</string></array>
  <key>WorkingDirectory</key><string>{ROOT}</string>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>{os.path.join(LOGS, 'dashboard.log')}</string>
  <key>StandardErrorPath</key><string>{os.path.join(LOGS, 'dashboard.log')}</string>
</dict></plist>
""")
    elif os.path.exists(PLIST):
        os.remove(PLIST)
    s = settings()
    s["autostart"] = bool(on)
    save_json(SETTINGS, s)
    return {"ok": True}


def scheduler():
    fired = set()
    while True:
        try:
            runs_status()                    # notices a run that ended (state + Mac notification) with no page open
            s = settings()
            now = datetime.now().strftime("%H:%M")
            day = datetime.now().strftime("%Y-%m-%d")
            for kind, key in (("round", "rounds"), ("inbox", "inbox")):
                conf = s.get(key) or {}
                tag = f"{day} {now} {kind}"
                if conf.get("enabled") and now in (conf.get("times") or []) and tag not in fired:
                    fired.add(tag)
                    try:
                        start_run(kind)
                    except ValueError:
                        pass                          # something else is running: skip this slot
        except Exception:
            pass
        time.sleep(20)


# ================================================================================================ http
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _local(self):
        # the page must come from this server: refuse requests from other sites (DNS rebinding / CSRF)
        host = (self.headers.get("Host") or "").split(":")[0]
        origin = self.headers.get("Origin") or ""
        return host in ("127.0.0.1", "localhost") and (not origin or re.match(r"^http://(127\.0\.0\.1|localhost):\d+$", origin))

    def do_GET(self):
        if not self._local():
            return self._send(403, {"error": "forbidden"})
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                return self._send(200, open(os.path.join(APP, "index.html"), "rb").read(), "text/html; charset=utf-8")
            if path == "/api/state":
                return self._send(200, state())
            if path == "/api/overview":
                return self._send(200, overview())
            q = dict(parse_qsl(urlparse(self.path).query or ""))
            if path == "/api/activity":
                return self._send(200, activity(q.get("run"), int(q.get("since") or 0)))
            if path == "/api/event":
                return self._send(200, event_detail(q.get("run"), int(q.get("i") or 0)))
            if path == "/api/runlog":
                return self._send(200, run_log(q.get("run")))
            if path == "/api/history":
                return self._send(200, history(q))
            if path == "/api/history/item":
                return self._send(200, history_item(q.get("id")))
            if path == "/api/runs":
                return self._send(200, {"runs": all_runs()})
            if path == "/api/export":
                body = export_yaml(with_secrets="secrets=1" in (urlparse(self.path).query or ""))
                self.send_response(200)
                self.send_header("Content-Type", "application/x-yaml; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="job-pipeline-settings.yaml"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            return self._send(404, {"error": "not found"})
        except Exception as e:
            return self._send(500, {"error": str(e)[:300]})

    def do_POST(self):
        if not self._local():
            return self._send(403, {"error": "forbidden"})
        path = urlparse(self.path).path
        try:
            if path == "/api/resume":
                from urllib.parse import unquote
                return self._send(200, save_resume(unquote(self.headers.get("X-Filename") or "resume.pdf"), self._body()))
            if path == "/api/photo":
                from urllib.parse import unquote
                return self._send(200, save_photo(unquote(self.headers.get("X-Filename") or "photo"), self._body()))
            if path == "/api/import":
                q = urlparse(self.path).query or ""
                return self._send(200, import_yaml(self._body().decode("utf-8", "replace"),
                                                   include_secrets="secrets=0" not in q, include_criteria="criteria=1" in q))
            body = json.loads(self._body() or b"{}")
            if path == "/api/config":
                return self._send(200, update_config(body))
            if path == "/api/run":
                return self._send(200, start_run(body.get("kind")))
            if path == "/api/criteria":
                return self._send(200, set_criteria(bool(body.get("custom")), body.get("text", "")))
            if path == "/api/stop":
                return self._send(200, stop_run())
            if path == "/api/answer":
                return self._send(200, save_answer(body["id"], body["answer"]))
            if path == "/api/done":
                return self._send(200, mark_done(body.get("ids") or []))
            if path == "/api/settings":
                s = settings()
                merge(s, body)
                save_json(SETTINGS, s)
                return self._send(200, s)
            if path == "/api/autostart":
                return self._send(200, set_autostart(bool(body.get("on"))))
            if path == "/api/test/gmail":
                return self._send(200, test_gmail())
            if path == "/api/test/ai":
                return self._send(200, test_ai())
            return self._send(404, {"error": "not found"})
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            return self._send(500, {"error": f"{type(e).__name__}: {str(e)[:300]}"})


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    threading.Thread(target=scheduler, daemon=True).start()
    url = f"http://127.0.0.1:{PORT}/"
    print(f"Job Pipeline dashboard: {url}  (keep this window open; Ctrl+C to stop)")
    if "--no-browser" not in sys.argv:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
