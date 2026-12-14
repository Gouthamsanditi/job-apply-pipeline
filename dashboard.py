#!/usr/bin/env python3
"""Job Search Desk — the data behind the candidate's dashboard artifact (the candidate's request).

  python dashboard.py build [out_dir]       snapshot of the pipeline's own files -> out_dir/main.json + apps.json
  python dashboard.py sync answers_dir      merge answers the candidate typed on the dashboard into candidate_answers.json

The artifact page only renders what `build` produced and saves the candidate's answers as answers/<question id> documents.
A Claude session moves both ways with the ArtifactData tool (the scheduled tasks do it after each run):
read answers -> `sync` -> `build` -> write snap/main. Nothing here talks to the network.
Everything in the snapshot is THE CANDIDATE'S data on a private artifact; no secrets (config.yaml) are read into it.
"""
import os
import re
import csv
import sys
import json
import glob
import hashlib
from collections import Counter, defaultdict
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
sys.path.insert(0, HERE)


def _load(path, default):
    try:
        return json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return default


def qid(key):
    """Stable document id for a queued question (its normalized text)."""
    return "q" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _norm_co(s):
    s = re.sub(r"[^a-z0-9 ]", " ", str(s or "").lower())
    s = re.sub(r"\b(inc|incorporated|ltd|limited|llc|corp|corporation|co|pvt|private|technologies|labs?|ai|hq)\b", " ", s)
    return "".join(s.split())


# ------------------------------------------------------------------------------------------------- pieces
def _audit():
    try:
        return list(csv.DictReader(open("apply_audit.csv", newline="", encoding="utf-8")))
    except OSError:
        return []


def _held_reason(r):
    why = (r.get("reason") or "").lower()
    if r.get("outcome") == "paused" or "not open to india" in why or "paused" in why:
        return "Not open to India"
    if r.get("outcome") == "skipped" or "your decision" in why:
        return "Skipped by your rules"
    if "hand-off" in why:
        return "Handed to you (CAPTCHA)"
    if "captcha" in why:
        return "CAPTCHA"
    if r.get("outcome") == "parked" or "never rendered" in why:
        return "Form never loads (parked)"
    if "submit unknown" in why:
        return "Unclear submit (check by hand)"
    if any(k in why for k in ("closed", "404", "410", "no longer", "not found", "filled")):
        return "Posting closed"
    if "not safe" in why or (r.get("waiting_on") or []):
        return "Question for you"
    return "Other"


def aid(msg_id):
    return "a" + hashlib.sha1(str(msg_id).encode("utf-8")).hexdigest()[:16]


def _action_items():
    """Open to-dos from inbox_actions.json (inbox_watch.py keeps every action item it has seen; reminders about
    the same task collapse to the newest one)."""
    groups = {}
    for mid, v in _load("inbox_actions.json", {}).items():
        if v.get("done"):
            continue
        key = (v.get("company", "").lower(), re.sub(r"\W+", " ", (v.get("action") or v.get("subject") or "").lower())[:28])
        item = {"id": aid(mid), "date": v.get("date", ""), "company": v.get("company", ""), "kind": v.get("kind", ""),
                "todo": v.get("action") or v.get("subject", ""), "deadline": v.get("deadline", ""),
                "link": v.get("link", ""), "subject": v.get("subject", ""), "ids": [aid(mid)]}
        if key in groups:
            item["ids"] = groups[key]["ids"] + item["ids"]
            if groups[key]["date"] > item["date"]:
                item = {**groups[key], "ids": item["ids"]}
        groups[key] = item
    return sorted(groups.values(), key=lambda x: (not x["deadline"], x["date"]), reverse=False)


def build():
    now = datetime.now()
    store = _load("external_jobs.json", [])
    by_url = {j.get("external_apply_url"): j for j in store}
    applied = set(_load("applied_jobs.json", []))
    status = _load("application_status.json", {})
    na_raw = _load("not_applied_jobs.json", [])
    na = na_raw if isinstance(na_raw, list) else list(na_raw.values())
    audit = _audit()

    # applications the candidate has SENT: latest audit row per URL with outcome submitted
    sent = {}
    for r in audit:
        if r.get("outcome") in ("submitted", "duplicate") and r.get("url"):
            sent[r["url"]] = r
    st_by_co = {_norm_co(k): v for k, v in status.items()}
    apps = []
    for u, r in sent.items():
        co = (by_url.get(u) or {}).get("company") or r.get("company") or ""
        s = st_by_co.get(_norm_co(co)) or st_by_co.get(_norm_co((by_url.get(u) or {}).get("company")))
        apps.append({"company": co[:60], "title": (r.get("title") or (by_url.get(u) or {}).get("title") or "")[:90],
                     "ats": r.get("ats") or "", "date": (r.get("timestamp") or "")[:10], "url": u[:300],
                     "status": (s or {}).get("status") or "sent", "status_date": (s or {}).get("date") or "",
                     "source": (by_url.get(u) or {}).get("source") or ""})
    apps.sort(key=lambda a: a["date"], reverse=True)

    # day series: sent per day (audit) and replies per day (inbox status, by company)
    days = [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(27, -1, -1)]
    sent_day = Counter(r["timestamp"][:10] for r in sent.values() if r.get("timestamp"))
    reply_day = defaultdict(Counter)
    for v in status.values():
        if v.get("date"):
            reply_day[v["date"][:10]][v.get("status") or "other"] += 1
    cost_day = Counter()
    for r in audit:
        try:
            cost_day[(r.get("timestamp") or "")[:10]] += float(r.get("cost_usd") or 0)
        except ValueError:
            pass
    series = [{"day": d, "sent": sent_day.get(d, 0), "rejection": reply_day[d].get("rejection", 0),
               "positive": reply_day[d].get("assessment", 0) + reply_day[d].get("interview", 0),
               "cost": round(cost_day.get(d, 0.0), 2)} for d in days]

    st_count = Counter(v.get("status") for v in status.values())
    week = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    funnel = {"in_store": len(store), "tried": len({r["url"] for r in audit if r.get("url")}),
              "sent": len(applied), "sent_7d": sum(1 for a in apps if a["date"] >= week),
              "confirmed_co": st_count.get("confirmation", 0), "rejected_co": st_count.get("rejection", 0),
              "assessment_co": st_count.get("assessment", 0), "interview_co": st_count.get("interview", 0)}

    held = Counter(_held_reason(r) for r in na if r.get("external_apply_url") not in applied)
    src_store = Counter((j.get("source") or "other") for j in store)
    src_sent = Counter((by_url.get(u) or {}).get("source") or "other" for u in applied)
    sources = [{"source": s, "roles": src_store.get(s, 0), "sent": src_sent.get(s, 0)}
               for s in sorted(set(src_store) | set(src_sent), key=lambda s: -src_store.get(s, 0))]

    # questions waiting for the candidate (the same filter as `gh_filler.py --questions`, minus the rule-answered ones)
    q = _load("questions_for_you.json", {})
    known = _load("candidate_answers.json", {})
    inactive = {f"{(r.get('company') or '').lower()}|{(r.get('title') or '')[:40].lower()}" for r in na
                if r.get("outcome") in ("paused", "skipped")}

    def live(e):          # the same test as `gh_filler.py --questions`
        for job in e.get("asked_by", []):
            co, _, ti = job.partition(" — ")
            if not any(k.split("|")[1] and ti[:40].lower().startswith(k.split("|")[1][:30]) and
                       (co.lower().split()[0] in k.split("|")[0] or k.split("|")[0] in co.lower()) for k in inactive
                       if co.split()):
                return True
        return False

    held_now = {r.get("external_apply_url"): r for r in na if r.get("outcome") == "deferred"
                and r.get("external_apply_url") not in applied}
    try:        # only postings the apply step would still take (not paused / capped / closed / filtered out)
        import prefs
        import gh_filler as gf
        import apply_with_browser_use as awb
        cfg = awb.load_config()
        unheld = {u: {k: v for k, v in r.items() if k != "held_with"} for u, r in held_now.items()}
        live_urls = {j.get("external_apply_url") for j in gf.candidate_pool(
            store, applied, unheld, set(gf.DEFAULT_ATS.split(",")), india_only=bool(cfg.get("onlyRolesOpenToIndia")),
            excluded=gf._excluded_companies(cfg), hold_on_questions=False, max_years=cfg.get("maxRequiredYears"),
            loc_ok=lambda t: prefs.location_ok(cfg, t))}
        held_now = {u: r for u, r in held_now.items() if u in live_urls}
    except Exception:
        pass

    def holds_a_job(e):
        """Is a posting held on this very question right now? A held posting's reason quotes the question it waits on
        ("not safe: 'Photo'"); the queue also records the URLs of postings that asked it (from )."""
        if any(u in held_now for u in e.get("urls") or []):
            return True
        qt = re.sub(r"\s+", " ", (e.get("question") or "")).strip().lower()[:40]
        return bool(qt) and any(qt in re.sub(r"\s+", " ", (r.get("reason") or "")).lower() for r in held_now.values())

    questions = []
    for k, e in q.items():
        # a "moot" question that still holds a posting is a DECISION for the candidate (write it, or skip roles that ask it):
        # the AI-tool trap, a photo, a team pick, a puzzle — hidden until so those holds never cleared
        decision = bool(e.get("moot")) and not str(e.get("moot")).startswith("answered automatically") and holds_a_job(e)
        if e.get("answer") not in (None, "", []) or (e.get("moot") and not decision) or k in known or not live(e):
            continue
        questions.append({"id": qid(k), "key": k, "question": (e.get("question") or k)[:500], "decision": decision,
                          "decision_why": str(e.get("moot") or "")[:240] if decision else "",
                          "options": [str(o)[:120] for o in (e.get("options_seen") or [])[:40]],
                          "required_on": e.get("required_on", 0), "asked_by": (e.get("asked_by") or [])[:6],
                          "asked_by_n": len(e.get("asked_by") or []), "why": (e.get("why") or "")[:200],
                          "first_seen": e.get("first_seen") or ""})
    questions.sort(key=lambda x: (not x["decision"], -x["required_on"], -x["asked_by_n"]))
    # answers Claude inferred for the candidate (the candidate's go-pinegrid ): listed so the candidate can review and correct them
    inferred = []
    for k, v in known.items():
        if str(v.get("source", "")).startswith("inferred by Claude"):
            e = q.get(k) or {}
            ans = v.get("answer")
            inferred.append({"id": qid(k), "key": k, "question": (v.get("question") or k)[:500],
                             "answer": "; ".join(ans) if isinstance(ans, list) else str(ans)[:2000],
                             "options": [str(o)[:120] for o in (e.get("options_seen") or [])[:40]],
                             "required_on": e.get("required_on", 0), "asked_by": (e.get("asked_by") or [])[:6],
                             "asked_by_n": len(e.get("asked_by") or []), "why": "", "inferred": True})

    handoff = [v for v in _load("handoff_status.json", {}).values() if v.get("state") == "waiting for you"]
    rounds = []
    try:
        rounds = [l.strip() for l in open("logs/rounds.log", encoding="utf-8") if l.strip()][-5:]
    except OSError:
        pass
    manual = [{"company": r.get("company", ""), "title": (r.get("title") or "")[:80], "url": r.get("external_apply_url", "")}
              for r in na if "bamboohr.com" in (r.get("external_apply_url") or "")
              and "hand-off tab closed" in (r.get("reason") or "")]

    return {"generated_at": now.strftime("%Y-%m-%d %H:%M"), "funnel": funnel, "series": series,
            "held": [{"reason": k, "n": v} for k, v in held.most_common()], "sources": sources[:12],
            "apps": apps[:600], "apps_total": len(apps), "actions": _action_items(), "handoff": handoff,
            "manual": manual, "questions": questions, "inferred": inferred, "rounds": rounds,
            "schedule": "Rounds run at 10:00 and 21:00; the inbox is checked at 09:00 and 18:00."}


# ------------------------------------------------------------------------------------------------- sync
def sync(answers_dir):
    """answers/<id>.json documents (saved by `ArtifactData list ... out_dir`) -> candidate_answers.json.
    An answer is the candidate's, verbatim: it is checked BEFORE every rule on every future form asking that question."""
    q = _load("questions_for_you.json", {})
    by_id = {qid(k): k for k in q}
    known = _load("candidate_answers.json", {})
    n = 0
    for path in glob.glob(os.path.join(answers_dir, "**", "*.json"), recursive=True):
        doc = _load(path, {})
        doc = doc.get("data", doc) if isinstance(doc, dict) else {}
        k = by_id.get(doc.get("id") or os.path.splitext(os.path.basename(path))[0]) or doc.get("key")
        ans = doc.get("answer")
        if not k or ans in (None, "", []):
            continue
        if isinstance(ans, str):
            ans = ans.strip()[:2000]
        if known.get(k, {}).get("answer") == ans:
            continue
        # the dashboard's database keeps the answer as the candidate typed it (e.g. ). When a later decision
        # of the candidate's changed the local answer (pay screenshot notice 14 days ), every sync copied
        # the old text back over it. Apply a document only when it is newer than the local answer.
        at = str(doc.get("at") or "")[:10]
        cur = known.get(k) or {}
        if at and (at <= str(cur.get("dashboard_at") or "")[:10]
                   or at < max(re.findall(r"\d{4}-\d{2}-\d{2}", str(cur.get("source") or "")) or [""])):
            continue
        known[k] = {"question": (q.get(k) or {}).get("question") or doc.get("question") or k, "answer": ans,
                    "source": f"dashboard {datetime.now().strftime('%Y-%m-%d')}"}
        if at:
            known[k]["dashboard_at"] = at
        if k in q:
            q[k]["answer"] = ans
        n += 1
    if n:
        json.dump(known, open("candidate_answers.json", "w", encoding="utf-8"), indent=1, ensure_ascii=False)
        json.dump(q, open("questions_for_you.json", "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    # to-dos the candidate ticked: done/<id> documents (id = aid(message id))
    acts = _load("inbox_actions.json", {})
    by_aid = {aid(m): m for m in acts}
    d = 0
    for path in glob.glob(os.path.join(os.path.dirname(answers_dir.rstrip("/")) or ".", "done", "*.json")):
        doc = _load(path, {})
        doc = doc.get("data", doc) if isinstance(doc, dict) else {}
        for i in doc.get("ids") or [os.path.splitext(os.path.basename(path))[0]]:
            m = by_aid.get(i)
            if m and not acts[m].get("done"):
                acts[m]["done"] = True
                d += 1
    if d:
        json.dump(acts, open("inbox_actions.json", "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    print(f"synced {n} answer(s) and {d} finished to-do(s) from the dashboard")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "build"
    if cmd == "build":
        # two documents (the store caps one at 256 KB): snap/main and snap/apps (the applications table)
        out = sys.argv[2] if len(sys.argv) > 2 else "dashboard_out"
        os.makedirs(out, exist_ok=True)
        snap = build()
        apps = {"generated_at": snap["generated_at"], "apps": snap.pop("apps"), "apps_total": snap["apps_total"]}
        for name, doc in (("main", snap), ("apps", apps)):
            path = os.path.join(out, f"{name}.json")
            json.dump(doc, open(path, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
            if os.path.getsize(path) > 250_000:
                sys.exit(f"{path} is {os.path.getsize(path) // 1024} KB — over the store's 256 KB document cap")
        print(f"{out}/main.json {os.path.getsize(os.path.join(out, 'main.json')) // 1024} KB, apps.json "
              f"{os.path.getsize(os.path.join(out, 'apps.json')) // 1024} KB | {snap['funnel']['sent']} sent | "
              f"{len(snap['questions'])} questions | {len(snap['actions'])} to-dos")
    elif cmd == "sync":
        sync(sys.argv[2])
    else:
        sys.exit(__doc__)
