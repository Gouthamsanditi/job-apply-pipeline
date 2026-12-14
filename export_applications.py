#!/usr/bin/env python3
"""One Markdown file per application ATTEMPT, for a human-style quality review (the candidate's request, ).

    python export_applications.py            # write files for attempts not exported yet + rebuild the index
    python export_applications.py --rebuild  # rewrite every file (e.g. after the format changed)

Source of truth: the apply step's event log (logs/events_*.jsonl, kind "application", one per attempted posting since
), joined with the job description from external_jobs.json and the automatic answer review
(answer_reviews.json). Nothing is sent anywhere; the folder is git-ignored (personal data).

  applications/<YYYY-MM-DD>/<HHMMSS>_<company>_<title>__<outcome>.md   one attempt: front matter, outcome, gate
                                                                        findings, every question + answer + source,
                                                                        the job description
  applications/INDEX.md                                                 every attempt, newest first, with its review
  applications/reviews/<same name>.review.md                            written by the recruiter-review session

Outcomes: submitted (sent), duplicate (the ATS says already applied), deferred (held: not sent), paused (not open to
India), skipped (the candidate's rule). Only "submitted" and "duplicate" reached the employer.
"""
import os
import re
import sys
import glob
import json
import argparse
from datetime import datetime
import html as _html


def _plain(desc):
    """A stored job description as readable text: some sources keep it as (escaped) HTML ("&lt;h1 id=...")."""
    t = desc
    for _ in range(2):                          # some boards escape twice
        if "&lt;" in t or "&amp;" in t or "&quot;" in t:
            t = _html.unescape(t)
    if not re.search(r"<(p|div|h\d|li|ul|ol|br|span|strong)\b", t, re.I):
        return t
    t = re.sub(r"(?i)<\s*li[^>]*>", "\n- ", t)
    t = re.sub(r"(?i)<\s*h\d[^>]*>", "\n\n### ", t)
    t = re.sub(r"(?i)<\s*(br|/p|/div|/h\d|/ul|/ol)[^>]*>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r"\n\s*\n\s*\n+", "\n\n", t).strip()

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "applications")
REVIEWS = os.path.join(OUT, "reviews")


def _slug(s, n=40):
    s = re.sub(r"[^A-Za-z0-9]+", "-", str(s or "")).strip("-")
    return (s[:n].rstrip("-") or "x")


def _events():
    for f in sorted(glob.glob(os.path.join(HERE, "logs", "events_*.jsonl"))):
        for line in open(f, encoding="utf-8", errors="replace"):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("kind") == "application" and e.get("url"):
                e["_log"] = os.path.basename(f)
                yield e


def _load(name, default):
    try:
        return json.load(open(os.path.join(HERE, name), encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _name(e):
    t = datetime.fromtimestamp(e.get("t", 0))
    return (t.strftime("%Y-%m-%d"),
            f"{t:%H%M%S}_{_slug(e.get('company'), 30)}_{_slug(e.get('title'), 50)}__{e.get('outcome') or 'unknown'}")


def _cell(s):
    return str(s if s is not None else "").replace("\n", " ").replace("|", "\\|").strip()


SOURCES = {"candidate": "the candidate's own stored answer", "known": "the candidate's own stored answer", "human": "left for the candidate (not filled)",
           "llm": "written by the answer model", "ask": "unanswered"}


def _src(s):
    s = str(s or "")
    if s.startswith("rule:"):
        return f"fixed rule ({s[5:]})"
    return SOURCES.get(s, s or "-")


def render(e, store, reviews):
    when = datetime.fromtimestamp(e.get("t", 0))
    job = store.get(e["url"]) or {}
    rv = reviews.get(e["url"])
    if rv and rv.get("sent") and abs((datetime.strptime(rv["sent"][:16], "%Y-%m-%d %H:%M") - when).total_seconds()) > 3 * 3600:
        rv = None                     # the review is of another attempt at the same posting
    resume = e.get("resume") or ""
    L = ["---",
         f"company: {json.dumps(e.get('company') or '')}",
         f"title: {json.dumps(e.get('title') or '')}",
         f"outcome: {e.get('outcome') or ''}",
         f"reached_employer: {str(e.get('outcome') in ('submitted', 'duplicate')).lower()}",
         f"attempted_at: {when:%Y-%m-%d %H:%M:%S}",
         f"platform: {e.get('platform') or ''}",
         f"url: {e['url']}",
         f"location: {json.dumps(e.get('location') or job.get('location') or '')}",
         f"resume_sent: {json.dumps(resume)}",
         f"auto_review: {(rv or {}).get('verdict') or 'none'}",
         f"event_log: {e.get('_log')}",
         "---", "",
         f"# {e.get('company')} — {e.get('title')}", ""]
    out = e.get("outcome") or ""
    meaning = {"submitted": "SENT to the employer", "duplicate": "the job site said the candidate had already applied",
               "deferred": "NOT sent: held by the safety gate", "paused": "NOT sent: not open to people in India",
               "skipped": "NOT sent: skipped by the candidate's own rule"}.get(out, out)
    L += [f"**Outcome:** {out} — {meaning}  ",
          f"**When:** {when:%Y-%m-%d %H:%M}  ·  **Platform:** {e.get('platform')}  ·  **Location:** {e.get('location') or job.get('location') or '-'}  ",
          f"**Résumé sent:** {resume or '-'}  ·  **Questions on the form:** {e.get('questions', 0)}  ·  "
          f"**Model cost:** ${e.get('cost', 0)}  ·  **Seconds:** {e.get('seconds', '-')}  "]
    if e.get("submit"):
        L.append(f"**Submit:** {e.get('submit')} — {_cell(e.get('submit_detail'))[:300]}  ")
    for k, label in (("paused", "Paused because"), ("skipped", "Skipped because")):
        if e.get(k):
            L.append(f"**{label}:** {_cell(e.get(k))}  ")
    L.append(f"**Apply page:** {e['url']}")
    L.append("")

    gate = [(lbl, e.get(k) or []) for k, lbl in (("blockers", "Blockers (stop the submit)"), ("warnings", "Warnings"),
                                                ("needs_you", "Needs the candidate"), ("unanswered_required", "Required, unanswered"),
                                                ("fill_errors", "Fill errors"), ("mismatches", "Form held something else"))]
    if any(v for _, v in gate):
        L += ["## Safety gate findings", ""]
        for lbl, items in gate:
            for it in items:
                if isinstance(it, dict):
                    txt = " — ".join(_cell(it.get(k)) for k in ("q", "problem", "error", "intended", "on_form") if it.get(k))
                else:
                    txt = _cell(it)
                L.append(f"- **{lbl}:** {txt}")
        L.append("")

    if rv:
        L += ["## Automatic answer review (answer_review.py)", "",
              f"Verdict: **{rv.get('verdict')}** — {_cell(rv.get('summary'))}", ""]
        for f in rv.get("findings") or []:
            L.append(f"- {f.get('severity')} / {f.get('kind')}: *{_cell(f.get('question'))[:160]}* — {_cell(f.get('problem'))}"
                     + (f" Better: \"{_cell(f.get('better_answer'))}\"" if f.get("better_answer") else ""))
        L.append("")

    fields = e.get("fields") or []
    L += [f"## Questions and answers ({len(fields)})", "",
          "Source: *fixed rule* = deterministic rule from the candidate's profile/config; *the candidate's own stored answer* = an answer the candidate gave or "
          "approved (candidate_answers.json); *written by the answer model* = generated for this form.", ""]
    for i, f in enumerate(fields, 1):
        req = "required" if f.get("required") else "optional"
        kind = "choice" if f.get("select") else "text"
        L.append(f"### {i}. {f.get('q')}")
        L.append(f"*{req} · {kind} · source: {_src(f.get('from'))}*" + (f" · note: {_cell(f.get('note'))}" if f.get("note") else ""))
        L.append("")
        ans = str(f.get("answer") or "").strip()
        L += ["> " + line if line else ">" for line in (ans or "(blank)").splitlines()]
        on_form = str(f.get("on_form") or "").strip()
        if on_form and re.sub(r"\W+", "", on_form.lower()) != re.sub(r"\W+", "", ans.lower()):
            L += ["", f"On the form after filling: `{_cell(on_form)[:400]}`"]
        L.append("")

    desc = (job.get("description") or "").strip()
    L += ["## Job description", ""]
    if desc:
        meta = " · ".join(x for x in (f"posted {job.get('date_posted')}" if job.get("date_posted") else "",
                                      f"found via {job.get('source')}" if job.get("source") else "") if x)
        if meta:
            L += [f"*{meta}*", ""]
        L.append(_plain(desc))
    else:
        L.append("(not stored for this posting — open the apply page above)")
    L.append("")
    return "\n".join(L)


# config.yaml holds passwords and API keys: only these keys are copied for the reviewer (an ALLOW-list)
SAFE_CONFIG = ("experience", "education", "employment", "noticePeriod", "salaryMinimum", "willingToRelocate",
               "onlyRolesOpenToIndia", "maxRequiredYears", "attestAiPolicy", "assumeWhenClose", "additionalContext",
               "positions", "resumeVariants")
SAFE_PERSONAL = ("First Name", "Last Name", "Pronouns", "City", "State", "Linkedin", "Website")


def write_candidate_facts():
    """applications/CANDIDATE_FACTS.md: what the answers must agree with — the candidate's résumés, the safe part of the candidate's config and
    every answer the candidate gave or approved. The reviewer reads this instead of config.yaml."""
    import yaml
    cfg = yaml.safe_load(open(os.path.join(HERE, "config.yaml"), encoding="utf-8")) or {}
    L = ["# Candidate facts (for reviewing the candidate's applications)", "",
         f"Generated {datetime.now():%Y-%m-%d %H:%M} by export_applications.py from the candidate's résumés, the safe part of "
         "config.yaml (no secrets) and candidate_answers.json. When these disagree, the newest dated statement wins.", ""]
    pi = cfg.get("personalInfo") or {}
    L += ["## Identity", ""] + [f"- {k}: {pi.get(k)}" for k in SAFE_PERSONAL if pi.get(k)] + [""]
    L += ["## Profile settings (config.yaml, allow-listed keys)", "", "```yaml",
          yaml.safe_dump({k: cfg.get(k) for k in SAFE_CONFIG if k in cfg}, sort_keys=False, allow_unicode=True, width=120),
          "```", ""]
    for variant in ("SWE", "FDE"):
        p_ = os.path.join(HERE, "resume", variant, "Alex_Resume.txt")
        if os.path.exists(p_):
            L += [f"## Résumé — {variant} version (resume/{variant}/Alex_Resume.pdf)", "", "```",
                  open(p_, encoding="utf-8", errors="replace").read().strip(), "```", ""]
    ans = _load("candidate_answers.json", {})
    L += [f"## Stored answers ({len(ans)}) — the candidate's own words or answers the candidate approved; SKIP = the role is skipped", ""]
    for k, v in sorted(ans.items(), key=lambda kv: str(kv[1].get("question", "")).lower()):
        a = v.get("answer")
        a = "; ".join(map(str, a)) if isinstance(a, list) else str(a)
        L.append(f"- **{_cell(v.get('question') or k)[:200]}** → {_cell(a)[:1200]}  \n  *source: {_cell(v.get('source'))[:160]}*")
    L.append("")
    with open(os.path.join(OUT, "CANDIDATE_FACTS.md.tmp"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(L))
    os.replace(os.path.join(OUT, "CANDIDATE_FACTS.md.tmp"), os.path.join(OUT, "CANDIDATE_FACTS.md"))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true", help="rewrite every file")
    args = ap.parse_args(argv)
    store = {j.get("external_apply_url"): j for j in _load("external_jobs.json", []) if j.get("external_apply_url")}
    reviews = _load("answer_reviews.json", {})
    os.makedirs(REVIEWS, exist_ok=True)
    rows, new = [], 0
    for e in _events():
        day, base = _name(e)
        path = os.path.join(OUT, day, base + ".md")
        if args.rebuild or not os.path.exists(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as fh:
                fh.write(render(e, store, reviews))
            os.replace(path + ".tmp", path)
            new += 1
        rv = os.path.join(REVIEWS, base + ".review.md")
        rows.append((e.get("t", 0), day, base, e, os.path.exists(rv)))
    rows.sort(key=lambda r: -r[0])
    sent = sum(1 for r in rows if r[3].get("outcome") in ("submitted", "duplicate"))
    L = ["# Application attempts", "",
         f"Rebuilt {datetime.now():%Y-%m-%d %H:%M}. {len(rows)} attempts, {sent} reached the employer. "
         f"Recruiter reviews written: {sum(1 for r in rows if r[4])}.", "",
         "| When | Company | Role | Outcome | Auto review | Recruiter review | File |", "|---|---|---|---|---|---|---|"]
    for t, day, base, e, reviewed in rows:
        rv = reviews.get(e["url"]) or {}
        L.append(f"| {datetime.fromtimestamp(t):%m-%d %H:%M} | {_cell(e.get('company'))} | {_cell(e.get('title'))[:60]} | "
                 f"{e.get('outcome')} | {rv.get('verdict', '-') if e.get('outcome') == 'submitted' else '-'} | "
                 f"{'[yes](reviews/' + base + '.review.md)' if reviewed else 'no'} | [open]({day}/{base}.md) |")
    with open(os.path.join(OUT, "INDEX.md.tmp"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(L) + "\n")
    os.replace(os.path.join(OUT, "INDEX.md.tmp"), os.path.join(OUT, "INDEX.md"))
    try:
        write_candidate_facts()
    except Exception as e:                  # the attempt files matter more than this summary
        print(f"export_applications: candidate facts not written ({type(e).__name__}: {e})")
    print(f"export_applications: {new} new file(s), {len(rows)} attempts indexed -> {os.path.relpath(OUT, os.getcwd())}/INDEX.md")


if __name__ == "__main__":
    sys.exit(main())
