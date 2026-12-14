#!/usr/bin/env python3
"""
Step 4 — FILL a Greenhouse form deterministically, at human pace, then hand the READ-BACK to the
verifier (step 5). Driven over raw CDP against the dedicated stealth Chrome on :9333 — the same
residential browser the agent uses — so nothing about the network fingerprint changes.

Design points, each from inspecting real forms before writing this:
  * join key       API field `name` == DOM element id (first_name, question_36833170002, ...)
  * text           click-to-focus, then typed per KEYSTROKE (Input.dispatchKeyEvent keyDown/keyUp)
                   with log-normal HumanPacer delays — genuine key events, never an instant value-set
  * react-select   <input role=combobox>: open, narrow by typing, click the EXACT option, read back
  * files          DOM.setFileInputFiles onto the hidden input (the proven upload_file_direct path)
  * conditionals   the API and DOM disagree on EEO: the DOM shows `hispanic_ethnicity` (absent from
                   the API) and only reveals `race` after it is answered. So after the planned fields,
                   the filler re-scans for newly visible fields, reads their labels + options from the
                   DOM, resolves them with the same Resolver rules, and fills them — looping until
                   nothing new appears.
  * read-back      every field's ACTUAL DOM value is collected and given to the verifier, which is what
                   catches a value that landed in the wrong field or did not stick at all.

FILL-ONLY by default: nothing is submitted. submit exists but refuses unless explicitly enabled.

PLATFORMS — one pipeline and one set of gates; each platform supplies only its widgets:
  greenhouse  GreenhouseFiller  API field name == DOM id; react-select; custom domains via the embed URL
  ashby       AshbyFiller       every field sits in [data-field-path=<API path>]; Yes/No buttons, radios,
                                dropdowns, geo-autocomplete, react-datepicker; EEOC survey is DOM-only;
                                every button is type=submit and there is no <form> -> text-based guard
  lever       LeverFiller       named controls; cards defined in hidden JSON; native <select>s set by value
                                (clicking one opens a macOS menu that stalls automation); the résumé upload
                                triggers an AUTOFILL that must settle before typing; hCaptcha is never solved

    python gh_filler.py --url <job url> --show             # fill-only one posting, print every field
    python gh_filler.py --limit 8 --ats ashby,lever        # fill-only the next 8 postings from the pool
    python gh_filler.py --submit --limit 5                 # SUBMIT the ones that pass every gate
"""
import os
import re
import sys
import json
import random
import hashlib
import time
import asyncio
import argparse

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gh_fastpath as g                       # noqa: E402
import prefs                                   # noqa: E402  where the candidate works
import events as ev                            # noqa: E402  the dashboard's Activity record
import statelock                               # noqa: E402  one lock for the shared record files

# several apply workers run at once, one per group of job sites, each
# with ITS OWN Chrome — the port comes from JOB_PIPELINE_CDP_PORT (default 9333, the original apply browser).
# Never 9222 (the candidate's LinkedIn bot browser), 9335 (hand-off) or 9337 (test).
_CDP_PORT = (os.environ.get("JOB_PIPELINE_CDP_PORT") or "9333").strip()
assert _CDP_PORT.isdigit() and _CDP_PORT not in ("9222", "9335", "9337"), f"apply browser port {_CDP_PORT} is reserved"
CDP_HTTP = f"http://localhost:{_CDP_PORT}"
STOP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "STOP_APPLY")   # graceful stop for all workers
# the rounds loop ends a round's slow tail with STOP_ROUND. The Ashby worker runs in its own lane across
# rounds (_runners/ashby_lane.sh sets JOB_PIPELINE_LANE) and ignores it; STOP_APPLY still stops everyone.
ROUND_STOP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "STOP_ROUND")


def _stop_requested():
    if os.path.exists(STOP_FILE):
        return STOP_FILE
    if os.path.exists(ROUND_STOP_FILE) and not os.environ.get("JOB_PIPELINE_LANE"):
        return ROUND_STOP_FILE
    return None
# the platforms an apply run draws from by default (bamboohr is NOT: see main)
DEFAULT_ATS = "greenhouse,ashby,lever,workable,workable_view,recruitee,breezy,jobvite,ripplehire,dayforce,smartrecruiters"
# forms with a CAPTCHA the pipeline never solves: filled in the visible hand-off browser, THE CANDIDATE finishes them
HANDOFF_ATS = {"bamboohr", "keka", "jazzhr"}       # CAPTCHA forms: filled, then left open for the candidate (handoff_run)


# ---- retries that can change nothing are skipped : 313 of 923 attempts (39% of the spend) had been
# held AGAIN for the identical reason — the same posting re-tried every round (Heritage 22x, Riverforge 21x, ...)
RETRY_HELD_AFTER_DAYS = 7          # a hold is re-tried anyway after this long (forms and postings change)
PARK_AFTER_RENDER_FAILS = 3        # a form that never renders this many times in a row is parked


def _code_sig():
    """The code that fills and judges forms: a change can clear a hold or make a form render."""
    h = hashlib.sha1()
    for name in ("gh_fastpath.py", "gh_filler.py"):
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name), "rb") as fh:
                h.update(fh.read())
        except OSError:
            h.update(b"-")
    return h.hexdigest()[:16]


def _hold_base():
    """Everything a hold depends on except the per-posting answers: code, settings, the candidate's saved answers."""
    h = hashlib.sha1(_code_sig().encode())
    for path in ("config.yaml", g.ANSWERS_FILE):
        try:
            with open(path, "rb") as fh:
                h.update(fh.read())
        except OSError:
            h.update(b"-")
    return h.hexdigest()


def hold_signature(waiting_on, base=None):
    """What a held application's outcome depended on. Equal signature = the same form would be held the same way."""
    try:
        queue = json.load(open(g.QUESTIONS_FILE, encoding="utf-8"))
    except (OSError, ValueError):
        queue = {}
    h = hashlib.sha1((base or _hold_base()).encode())
    for k in sorted(waiting_on or []):       # the questions it waits on: answering one changes the signature
        h.update(k.encode("utf-8"))
        h.update(json.dumps((queue.get(k) or {}).get("answer"), sort_keys=True, default=str).encode("utf-8"))
    return h.hexdigest()[:16]


_HUMAN_ONLY_HOLD = re.compile(r"record (a |an )?[\w\s–-]{0,20}video|\bloom\.com|video (introduction|response|answer)|"
    r"\bvideo\b.{0,60}\b(loom|youtube|vimeo)\b|\b(loom|youtube|vimeo)\b.{0,40}\bvideo\b|"
                              r"\bpan (card|number|no\b)|'pan\b|aadhaa?r|passport (number|no)|date of birth|"
                              r"right to work document|upload (information|a copy|your (portfolio|transcripts?|work))|"
                              r"transcripts?\b|personal project .{0,40}(url|link|live)|(url|link) (of|to) (a |your )?personal project|"
                              r"typeform\.com|education (start|end) month|'(start|end) date month'|"
                              r"to fairly assess candidates|(do not|don.t|not to) use (any )?ai|"
                              r"without (using |the use of )?(any )?ai (tools|assistance)|"
                              # a required "Photo" upload (3 jobs, each re-filled twice)
                              r"'(your |a |recent |passport[- ]size )?(photo(graph)?|headshot|profile (photo|picture))'|"
                              # Breezy's required Education / Work History entry editors: not driven by the filler yet
                              # (MAPLEGRID, Clearfield re-filled every round). They wait, or RETRY_HELD_AFTER_DAYS.
                              # Ashby's "Education History" (Coppergrid) and Dayforce's "... History (at least one entry)"
                              r"not safe: .*'(work history|education|(education|employment|work) history( \(at least one entry\))?)'|"
                              # (SmartRecruiters' Experience / Education entry editors were here until the filler
                              # now types one entry each from the candidate's profile, SmartRecruitersFiller._sr_entry)
                              # Rivergrid: references incl. the candidate's current manager, Yes / No only (the candidate's call)
                              r"not safe: .*may we contact references|"
                              # Sunlabs: Globex's funding stage is not on record (question 8 of the 12-10 report)
                              r"not safe: .*kind of start-?ups? have you worked", re.I)


# the part of _HUMAN_ONLY_HOLD an employer asks on every form (not one posting's question): holds its other postings too
_ID_HOLD = re.compile(r"\bpan (card|number|no\b)|'pan\b|aadhaa?r|passport (number|no)|date of birth|"
                      r"'(your |a |recent |passport[- ]size )?(photo(graph)?|headshot|profile (photo|picture))'|"
                      r"not safe: .*may we contact references", re.I)    # Rivergrid: on every form of theirs (question 14)


_HIS_DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "his_data_sig.json")


def _his_data_time():
    """When THE CANDIDATE'S data last changed: config.yaml WITHOUT the company skip / exclude lists, plus the candidate's saved answers. A
    fingerprint, not the file times: on three skip-list edits re-released every 'only the candidate can clear' hold
    (Stonelabs, Ironstack, GSSTech re-filled round after round). First call: the files' times, as before."""
    import yaml
    try:
        cfg = yaml.safe_load(open("config.yaml", encoding="utf-8")) or {}
        for k in [k for k in cfg if re.match(r"(skip|exclude)", str(k), re.I)]:
            cfg.pop(k, None)
        ans = open(g.ANSWERS_FILE, "rb").read()
    except (OSError, ValueError, yaml.YAMLError):
        return max(_mtime_or0("config.yaml"), _mtime_or0(g.ANSWERS_FILE))
    fp = hashlib.sha1(json.dumps(cfg, sort_keys=True, default=str).encode("utf-8") + ans).hexdigest()
    try:
        st = json.load(open(_HIS_DATA_FILE))
    except (OSError, ValueError):
        st = {}
    if st.get("fp") == fp:
        return float(st.get("t") or 0)
    t = time.time() if st else max(_mtime_or0("config.yaml"), _mtime_or0(g.ANSWERS_FILE))
    try:
        statelock.atomic_json(_HIS_DATA_FILE, {"fp": fp, "t": t})
    except OSError:
        pass
    return t


def _mtime_or0(p_):
    try:
        return os.path.getmtime(p_)
    except OSError:
        return 0.0


def _attempt_age_days(rec):
    from datetime import datetime as _dt
    try:
        return (_dt.now() - _dt.strptime(str(rec.get("last_attempt"))[:19], "%Y-%m-%d %H:%M:%S")).total_seconds() / 86400
    except ValueError:
        return 1e9


# ---- unclear submits are settled from the mailbox : "Submit" was clicked but no confirmation page came.
# Never re-submitted blind; the application inbox decides. Of 10 such records, 5 had a "Thanks for applying" email
# (sent: Novastack, Willowpeak, Cloudgrid, Falconworks, CLEARGRID's retry) and 5 had none (never sent: CLEARGRID's first try stayed on the form,
# and its retry went through). READ-ONLY mailbox access: BODY.PEEK, nothing marked, moved or sent.
UNCLEAR_WAIT_HOURS = 3          # confirmations arrive within minutes; after this long, no email = not sent
_CONFIRM_MAIL = re.compile(r"thank(s| you) for (applying|your application|your interest|submitting)|application (has been |was )?"
                           r"(received|submitted)|we(['’]ve| have)? received your application|successfully (applied|submitted)|"
                           r"your application (to|for|is in good hands)", re.I)


def _company_names(rec, store_names):
    """Names a confirmation email would carry: the store's display name and the board token without suffixes."""
    tok = re.sub(r"[-_]?\d+$", "", str(rec.get("company") or "")).replace("-", " ").strip()
    # "harborfield" -> "Cloudgrid": board tokens often carry a careers / jobs / hq suffix the email does not
    short = re.sub(r"(?i)\s*(careers?|jobs|hiring|talent|hq|inc|team)$", "", tok).strip()
    names = {n for n in (store_names.get(rec.get("external_apply_url")), tok, short) if n and len(n) >= 3}
    return sorted(names, key=len, reverse=True)


def _confirmation_mail(cfg, names, since):
    """(subject, date) of an application-confirmation email naming one of `names` sent after `since`, else None.
    Raises on a mailbox error (the caller then leaves the record as it is)."""
    import imaplib
    import email as _email
    from email.header import decode_header, make_header
    from email.utils import parsedate_to_datetime
    M = imaplib.IMAP4_SSL(cfg["emailImapHost"], timeout=60)
    M.login(cfg.get("emailAddress") or cfg["email"], str(cfg.get("emailAppPassword") or ""))
    try:
        M.select('"[Gmail]/All Mail"', readonly=True)
        # Gmail's TEXT search matches the whole message, so a hit already names the company somewhere. Erring towards
        # "sent" only skips a retry; erring towards "not sent" would apply twice. (A job-title search was tried and
        # dropped: "Senior Software Engineer" matched other companies' confirmations.)
        for name in names:
            typ, data = M.search(None, "SINCE", since.strftime("%d-%b-%Y"), "TEXT", '"%s"' % name.replace('"', ""))
            for i in (data[0].split() if typ == "OK" and data and data[0] else [])[-20:]:
                t, d = M.fetch(i, "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM DATE)])")
                if t != "OK" or not d or not isinstance(d[0], tuple):
                    continue
                m = _email.message_from_bytes(d[0][1])
                subj = str(make_header(decode_header(m.get("Subject", ""))))
                try:
                    when = parsedate_to_datetime(m.get("Date")).astimezone().replace(tzinfo=None)
                except Exception:
                    continue
                if when >= since and _CONFIRM_MAIL.search(subj):
                    return subj, when.strftime("%Y-%m-%d %H:%M")
    finally:
        try:
            M.logout()
        except Exception:
            pass
    return None


@statelock.locked
def settle_unclear_submits(cfg, run_id, store, log=print):
    """Each 'submit unknown' record at least UNCLEAR_WAIT_HOURS old: a confirmation email -> recorded as submitted;
    none -> recorded as NOT sent and re-queued once; unclear twice -> left for the candidate (hand-off)."""
    import apply_with_browser_use as a
    from datetime import datetime, timedelta
    na = a.load_not_applied(a.NOT_APPLIED_FILE)
    todo = [(u, r) for u, r in na.items() if "submit unknown" in (r.get("reason") or "").lower()
            and _attempt_age_days(r) * 24 >= UNCLEAR_WAIT_HOURS]
    if not todo:
        return
    names_by_url = {j.get("external_apply_url"): j.get("company") for j in store}
    applied = a.load_applied("applied_jobs.json")
    cos = a.load_applied_companies(a.APPLIED_COMPANIES_FILE)
    audit = []
    for u, r in todo:
        since = datetime.strptime(str(r["last_attempt"])[:19], "%Y-%m-%d %H:%M:%S") - timedelta(minutes=5)
        try:
            hit = _confirmation_mail(cfg, _company_names(r, names_by_url), since)
        except Exception as e:                     # mailbox down: decide next batch
            log(f"  unclear submit {r.get('company')}: mailbox check failed ({type(e).__name__}) — left as is")
            continue
        if hit:
            applied.add(u)
            cos.add(a._norm_company(r.get("company") or ""))
            na.pop(u, None)
            outcome, reason = "submitted", f"unclear submit settled: confirmation email {hit[1]} '{hit[0][:80]}'"
        elif int(r.get("attempts") or 0) >= 2:
            r["reason"] = ("unclear submit twice and no confirmation email — not sent; left for you to apply by hand "
                           "(hand-off)")
            outcome, reason = "deferred", r["reason"]
        else:
            r["reason"] = (f"unclear submit checked {datetime.now():%Y-%m-%d %H:%M}: no confirmation email since "
                           f"{r['last_attempt']} — it was not sent; queued again")
            outcome, reason = "deferred", r["reason"]
        log(f"  unclear submit {r.get('company')}: {reason[:150]}")
        audit.append({"run_id": run_id, "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "outcome": outcome,
                      "mode": "SUBMIT", "ats": r.get("ats", ""), "title": r.get("title", ""), "company": r.get("company", ""),
                      "reason": reason, "url": u, "model": "mailbox-check", "steps": 0, "tokens": "", "cached_pct": "",
                      "out_tokens": "", "cost_usd": 0})
    a.save_applied("applied_jobs.json", applied)
    a.save_applied_companies(a.APPLIED_COMPANIES_FILE, cos)
    a.save_not_applied(a.NOT_APPLIED_FILE, na)
    if audit:
        a.append_apply_audit(a.APPLY_AUDIT_FILE, audit)


@statelock.locked
def _record_render_fail(url, token, plat, run_id, err):
    """A form that never rendered: count it (per filler version); park the posting after PARK_AFTER_RENDER_FAILS in a
    row. Cursor and Gradient (Ashby) never rendered 16 times each, and each try paid for an answer sheet."""
    import apply_with_browser_use as a
    na = a.load_not_applied(a.NOT_APPLIED_FILE)
    rec = na.get(url) or {"title": "", "company": token, "external_apply_url": url, "ats": plat, "source": plat,
                          "first_seen": run_id, "attempts": 0, "outcome": "deferred", "reason": ""}
    code = _code_sig()
    rec["render_failures"] = (rec.get("render_failures", 0) if rec.get("render_code") == code else 0) + 1
    rec["render_code"], rec["last_attempt"] = code, run_id
    rec["outcome"] = rec.get("outcome") or "deferred"
    rec["reason"] = f"fast-path: the form never rendered ({rec['render_failures']} in a row)"
    if rec["render_failures"] >= PARK_AFTER_RENDER_FAILS:
        rec["outcome"] = "parked"
        rec["reason"] = (f"fast-path parked: the form never rendered {rec['render_failures']} times in a row "
                         f"({str(err)[:80]}) — open it by hand; a filler update re-tries it")
    na[url] = rec
    a.save_not_applied(a.NOT_APPLIED_FILE, na)
    return rec["render_failures"]


def _load_list(path):
    """A state file as a list; a fresh copy has none yet (nothing found / applied so far)."""
    try:
        return json.load(open(path, encoding="utf-8"))
    except FileNotFoundError:
        return []



# BestEx (Workable) an option holding an icon read "SVGs not supported by this browser.Immediately", so the
# exact-text match for "Immediately" failed. An option's text is its text without icons or their fallback words.
_OPT_TEXT_JS = ("(n => { const c = n.cloneNode(true); c.querySelectorAll('svg').forEach(s => s.remove()); "
                "return (c.textContent || '').replace(/SVGs? (are )?not supported by (this|your) browser\\.?/gi, '').trim(); })")

class FillError(Exception):
    pass


class BotWall(FillError):
    """A job site answered with its bot wall (a CAPTCHA page instead of the form). Never solved; the site is left
    alone for BOTWALL_HOURS (logs/bot_walls.json) so repeated visits do not keep the block alive."""


BOTWALL_FILE = os.path.join("logs", "bot_walls.json")
BOTWALL_HOURS = 3


def _walled(plat):
    """The time the site's wall was seen, if within its rest (the entry's "hours", else BOTWALL_HOURS); else None."""
    try:
        w = (json.load(open(BOTWALL_FILE)) or {}).get(plat) or {}
        t = float(w.get("t") or 0)
        return w if time.time() - t < float(w.get("hours") or BOTWALL_HOURS) * 3600 else None
    except (OSError, ValueError, TypeError):
        return None


def _set_wall(plat, why, hours=None):
    import statelock
    with statelock.held():
        try:
            d = json.load(open(BOTWALL_FILE)) or {}
        except (OSError, ValueError):
            d = {}
        d[plat] = {"t": time.time(), "at": time.strftime("%Y-%m-%d %H:%M"), "why": str(why)[:200]}
        if hours:
            d[plat]["hours"] = hours
        statelock.atomic_json(BOTWALL_FILE, d)


# -03:31: Ashby showed reCAPTCHA at Submit on 4 of 6 sends (3 in the four hours before). Each one costs a
# full fill (~100 s, ~$0.30) and more attempts only lower the site's trust in this connection: CAPTCHA_REST_AFTER such
# CAPTCHAs on one site within CAPTCHA_WINDOW_MIN (all workers together) rest that site for CAPTCHA_REST_HOURS.
CAPTCHA_HITS_FILE = os.path.join("logs", "captcha_hits.json")
CAPTCHA_REST_AFTER, CAPTCHA_WINDOW_MIN, CAPTCHA_REST_HOURS = 3, 20, 1.0
WALL_WAIT_MIN = 75          # a worker whose every site rests waits for a rest ending within this, instead of ending


def _note_submit_captcha(plat, company):
    import statelock
    with statelock.held():
        try:
            d = json.load(open(CAPTCHA_HITS_FILE)) or {}
        except (OSError, ValueError):
            d = {}
        now = time.time()
        hits = [h for h in d.get(plat) or [] if now - float(h.get("t") or 0) < CAPTCHA_WINDOW_MIN * 60]
        hits.append({"t": now, "at": time.strftime("%H:%M"), "company": str(company)[:40]})
        d[plat] = hits
        statelock.atomic_json(CAPTCHA_HITS_FILE, d)
    if len(hits) >= CAPTCHA_REST_AFTER and not _walled(plat):
        _set_wall(plat, f"CAPTCHA at Submit {len(hits)} times in {CAPTCHA_WINDOW_MIN} min ("
                        + ", ".join(f"{h['at']} {h['company']}" for h in hits[-4:]) + ")", hours=CAPTCHA_REST_HOURS)
        return True
    return False


class BrowserLost(Exception):
    """The connection to the apply Chrome died or stopped answering (Chrome crashed or was relaunched). Handled like
    a dropped network: reconnect, retry the posting once — never after Submit was clicked."""


class PostingTimeout(Exception):
    """One posting ran past its deadline (jobTimeoutSeconds)."""


# one browser call; a dead connection fails within this instead of hanging (on a dead websocket held a
# round for 26 minutes before the OS gave up on it)
CDP_TIMEOUT = 45
_CONN_CLOSED = ("ConnectionClosedError", "ConnectionClosedOK", "ConnectionClosed", "InvalidStateError",
                "ConnectionResetError", "BrokenPipeError")


SUBMIT_STARTED = False     # set once a posting's Submit click begins; the network-retry path checks it


_NUMBERISH = re.compile(r"\s*[₹$€£]?\s*-?\d[\d,\s'’]*(\.\d+)?\s*")


def _as_number(x):
    """'11,500' / '₹ 1,15,000' / '11500.00' as a number; None when the text is not just a number."""
    t = str(x if x is not None else "").strip()
    if not t or not _NUMBERISH.fullmatch(t):
        return None
    try:
        return float(re.sub(r"[₹$€£,\s'’]", "", t))
    except ValueError:
        return None


def _same_typed(want, got):
    """The field holds what was typed, formatting aside: phone masks add spaces / dashes, and number fields add
    thousands separators (11500 shows as 11,500 — 74 applications were held on that before )."""
    a, b = _as_number(want), _as_number(got)
    if a is not None and b is not None:
        return a == b                    # two numbers: by value (11,500 == 11500, but 115.00 != 11500)
    if str(want or "").count("\n") > str(got or "").count("\n"):
        return False                     # paragraph breaks lost (the comparison below ignores whitespace)
    norm = lambda x: re.sub(r"[\s\-().]", "", str(x or ""))
    return norm(got) == norm(want)


def _fit_to(text, n):
    """Prose cut to a field's character limit: at the last sentence end that keeps at least half of it, else at a
    word end (closed with a full stop). Never mid-word. Copperpeak's 255-character "Why are you interested..."
    field kept the first 255 of a 446-character answer, the check saw a different text and the gate closed."""
    if len(text) <= n:
        return text
    cut = text[:n]
    ends = [m.end() for m in re.finditer(r"[.!?](?=\s|$)", cut)]
    if ends and ends[-1] >= n * 0.5:
        return cut[:ends[-1]].strip()
    sp = cut.rfind(" ", 0, n - 1)
    base = (cut[:sp] if sp > n * 0.5 else cut[:n - 1]).rstrip(" ,;:–—-")
    return base + "." if len(base) < n else base


class GreenhouseFiller:
    # JS that is true once the application form has rendered (Greenhouse: the first-name input)
    READY_JS = "!!document.getElementById('first_name')"
    # the FINAL submit control's text (anchored); a platform whose button says something else overrides it
    SUBMIT_RE = r"^\s*submit(\s+(your\s+)?application)?\s*$"
    # a URL that by itself proves the application went through (Greenhouse /confirmation, Lever /thanks);
    # a platform with its own confirmation route overrides it
    CONFIRM_URL_RE = r"confirmation|/thanks\b|[?&]success\b"

    def _submit_rx(self):
        """SUBMIT_RE as a JS RegExp expression, spliced into page scripts in place of SUBMIT_RX."""
        return f"new RegExp({json.dumps(self.SUBMIT_RE)}, 'i')"

    def __init__(self, pacer=None, cdp_http=CDP_HTTP, allow_submit=False):
        self.pacer = pacer or g.HumanPacer()
        self.cdp_http = cdp_http
        self.allow_submit = allow_submit
        self.c = self.s = self.target = None
        self.log = []          # (field, action, detail) — the audit of what the filler did
        self.fitted = {}       # field -> the answer as shortened to the field's maxlength (the answer is updated)

    # ------------------------------------------------------------------ plumbing
    async def _raw(self, method, params=None, session=True):
        """One CDP call, bounded: no answer in CDP_TIMEOUT, or a closed connection, raises BrowserLost."""
        try:
            return await asyncio.wait_for(self.c.send_raw(method, params or {}, session_id=self.s if session else None),
                                          CDP_TIMEOUT)
        except asyncio.TimeoutError:
            raise BrowserLost(f"{method}: Chrome did not answer in {CDP_TIMEOUT}s")
        except Exception as e:
            if type(e).__name__ in _CONN_CLOSED or "close frame" in str(e):
                raise BrowserLost(f"{method}: {type(e).__name__}: {str(e)[:80]}")
            raise

    async def _send(self, method, params=None):
        return await self._raw(method, params)

    async def _js(self, expr):
        r = await self._send("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
        if "exceptionDetails" in r:
            raise FillError(f"JS error: {r['exceptionDetails'].get('text')}")
        return r.get("result", {}).get("value")

    async def _sleep(self, s):
        await asyncio.sleep(s)

    async def open(self, url):
        from cdp_use.client import CDPClient
        ws = requests.get(self.cdp_http + "/json/version", timeout=5).json()["webSocketDebuggerUrl"]
        self.c = CDPClient(ws)
        try:
            await asyncio.wait_for(self.c.start(), CDP_TIMEOUT)
        except asyncio.TimeoutError:
            raise BrowserLost(f"could not connect to Chrome in {CDP_TIMEOUT}s")
        self.target = (await self._raw("Target.createTarget", {"url": "about:blank"}, session=False))["targetId"]
        self.s = (await self._raw("Target.attachToTarget", {"targetId": self.target, "flatten": True},
                                  session=False))["sessionId"]
        for d in ("Page", "Runtime", "DOM"):
            await self._send(f"{d}.enable")
        # A tab made by Target.createTarget opens in the BACKGROUND: document.hasFocus is false
        # there and inputs never take focus. Emulate focus now, bring the tab forward after load.
        await self._send("Emulation.setFocusEmulationEnabled", {"enabled": True})
        await self._send("Page.navigate", {"url": url})
        for _ in range(60):                                   # up to ~30s for the form to render
            await self._sleep(0.5)
            try:
                if await self._js(self.READY_JS):
                    break
            except FillError:
                pass                                          # mid-navigation
        else:
            raise FillError(f"form never rendered ({self.READY_JS})")
        await self._send("Page.bringToFront")
        await self._install_guard()
        await self._sleep(self.pacer.page_read())             # a person reads before they type

    async def _install_guard(self):
        """SAFETY: the submit guard is ALWAYS installed — in submit mode too. It swallows every form
        submission and every click on a submit control, except inside a one-shot window that
        submit opens for its own deliberate click. So a stray Enter or mis-click while FILLING can
        never send an application, whichever mode the filler is in. It lives in the DOCUMENT: a filler
        whose flow navigates to a new page (Jobvite's consent step) must install it again there."""
        await self._js("""(() => { window.__fillOnlySubmits = 0; window.__fpAllow = 0;
          // by TEXT, never by type: Ashby renders Upload, Yes/No and the real submit ALL as
          // type=submit, and has no <form> at all — so this click guard is the only protection there.
          const isSubmit = b => b && SUBMIT_RX.test((b.textContent || b.value || '').trim());
          document.addEventListener('submit', e => { if (window.__fpAllow > 0) return;
            e.preventDefault(); e.stopImmediatePropagation(); window.__fillOnlySubmits++; }, true);
          document.addEventListener('click', e => { const b = e.target.closest('button,input[type=submit]');
            if (!isSubmit(b) || window.__fpAllow > 0) return;
            e.preventDefault(); e.stopImmediatePropagation(); window.__fillOnlySubmits++; }, true);
          return true; })()""".replace("SUBMIT_RX", self._submit_rx()))

    async def close(self):
        """Bounded and quiet: closing a tab on a dead connection must not hang the run (or hide the real error)."""
        try:
            if self.c and self.target:
                await asyncio.wait_for(self.c.send_raw("Target.closeTarget", {"targetId": self.target}), 10)
        except Exception:
            pass
        finally:
            if self.c:
                try:
                    await asyncio.wait_for(self.c.stop(), 10)
                except Exception:
                    pass

    # ------------------------------------------------------------------ geometry + mouse
    async def _rect(self, el_id):
        # The page uses scroll-behavior:smooth. Measuring in the same call as scrollIntoView returned
        # the PRE-scroll position (y=3137 in an 863px viewport), so every click landed on nothing.
        # Scroll instantly, let layout settle, THEN measure.
        found = await self._js(f"""(() => {{ const e = document.getElementById({json.dumps(el_id)}); if (!e) return false;
            e.scrollIntoView({{block: 'center', behavior: 'instant'}}); return true; }})()""")
        if not found:
            return None
        await self._sleep(random.uniform(0.25, 0.45))
        return await self._js(
            f"""(() => {{ const e = document.getElementById({json.dumps(el_id)}); if (!e) return null;
                const r = e.getBoundingClientRect();
                return (r.width && r.height) ? {{x: r.left, y: r.top, w: r.width, h: r.height}} : null; }})()""")

    async def _click_xy(self, x, y):
        await self._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        await self._sleep(random.uniform(0.06, 0.18))
        for t in ("mousePressed", "mouseReleased"):
            await self._send("Input.dispatchMouseEvent",
                             {"type": t, "x": x, "y": y, "button": "left", "clickCount": 1})
            await self._sleep(random.uniform(0.04, 0.11))

    async def _click_id(self, el_id):
        # SAFETY: only ever click an actual control. Clicking a CONTAINER (a <fieldset> of checkboxes)
        # at a random point lands on whichever child is there: on Databricks that ticked "Ordinarily a
        # resident of Cuba, Iran, North Korea..." on an export-control question. Refuse outright.
        kind = await self._js(f"""(() => {{ const e = document.getElementById({json.dumps(el_id)});
            if (!e) return null;
            const ok = ['INPUT','TEXTAREA','SELECT','BUTTON'].includes(e.tagName) || e.getAttribute('role') === 'combobox';
            return ok ? 'control' : e.tagName; }})()""")
        if kind != "control":
            raise FillError(f"#{el_id} is a {kind or 'missing element'}, not a control — refusing to click into it")
        for attempt in range(2):
            r = await self._rect(el_id)
            if not r:
                raise FillError(f"#{el_id} not visible")
            # land somewhere inside the element, not dead centre every time
            x = r["x"] + r["w"] * random.uniform(0.3, 0.7)
            y = r["y"] + r["h"] * random.uniform(0.35, 0.65)
            # SAFETY: confirm the point really hits THIS field (or its react-select control) before
            # clicking. A mis-aimed click on an application form is how you hit Submit or a link.
            ok = await self._js(f"""(() => {{ const t = document.getElementById({json.dumps(el_id)});
                const h = document.elementFromPoint({x}, {y}); if (!t || !h) return false;
                const ctl = t.closest('[class*="select__control"]') || t.closest('[class*="control"]');
                return h === t || t.contains(h) || (ctl && ctl.contains(h)); }})()""")
            if ok:
                break
            if attempt == 0:      # a transient overlay (Clearlabs, first field right after load): look again once
                await self._sleep(random.uniform(1.0, 1.6))
        else:
            raise FillError(f"#{el_id}: click point would hit a different element — refused")
        await self._click_xy(x, y)

    async def _click_node(self, expr, what, block="center", any_element=False):
        """_click_id for a control that has no id: `expr` is a JS expression yielding the element. Same
        guards — it must be a real control (or an option's own <label>), and the random click point must
        land on it. Never on a link inside it: a label's inline <a> would navigate away mid-fill."""
        ok = await self._js(f"""(() => {{ const e = {expr}; if (!e) return 'missing';
            const ctl = {json.dumps(bool(any_element))} || ['INPUT','TEXTAREA','SELECT','BUTTON','LABEL'].includes(e.tagName)
                        || ['combobox','option','radio','checkbox','button'].includes(e.getAttribute('role'));
            if (!ctl) return 'a ' + e.tagName + ', not a control';
            e.scrollIntoView({{block: {json.dumps(block)}, behavior: 'instant'}}); return 'ok'; }})()""")
        if ok != "ok":
            raise FillError(f"{what}: {ok} — refusing to click")
        await self._sleep(random.uniform(0.25, 0.45))
        r = await self._js(f"""(() => {{ const e = {expr}; if (!e) return null; const b = e.getBoundingClientRect();
            return (b.width && b.height) ? {{x: b.left, y: b.top, w: b.width, h: b.height}} : null; }})()""")
        if not r:
            raise FillError(f"{what}: not visible")
        x = r["x"] + min(r["w"], 160) * random.uniform(0.3, 0.7)     # long labels: stay near the start
        y = r["y"] + r["h"] * random.uniform(0.35, 0.65)
        hit = await self._js(f"""(() => {{ const e = {expr}; const h = document.elementFromPoint({x}, {y});
            return !!e && !!h && (h === e || e.contains(h)) && !h.closest('a'); }})()""")
        if not hit:
            raise FillError(f"{what}: click point would hit a different element (or a link) — refused")
        await self._click_xy(x, y)

    # ------------------------------------------------------------------ keyboard
    _SPECIAL = {"\n": ("Enter", "Enter", 13), "\t": ("Tab", "Tab", 9)}

    async def _key(self, key, code, vk):
        for t in ("rawKeyDown", "keyUp"):
            await self._send("Input.dispatchKeyEvent",
                             {"type": t, "key": key, "code": code, "windowsVirtualKeyCode": vk})

    @staticmethod
    def _key_code(ch):
        """A letter, digit or space carries its physical key (code + keyCode) as a real keyboard's does: input
        formatters (autoNumeric on RippleHire's CTC box) read keydown's keyCode and drop a keystroke that has none."""
        if "0" <= ch <= "9":
            return {"code": f"Digit{ch}", "windowsVirtualKeyCode": ord(ch)}
        if ch.isascii() and ch.isalpha():
            return {"code": f"Key{ch.upper()}", "windowsVirtualKeyCode": ord(ch.upper())}
        if ch == " ":
            return {"code": "Space", "windowsVirtualKeyCode": 32}
        return {}

    _IN_TEXTAREA = "!!document.activeElement && document.activeElement.tagName === 'TEXTAREA'"

    PASTE_FROM = 120    # characters: a longer answer goes in the way people enter a drafted answer — pasted

    async def _type(self, text):
        if len(text) >= self.PASTE_FROM:
            # keystroke typing of essays was most of each application (a
            # Greenhouse form spent 229 s filling). A drafted answer is entered like a paste: a pause to compose,
            # then the text in a few sentence-sized pieces. insertText fires the beforeinput / input events React
            # reads (the same call puts textarea line breaks in, see below) and is never a key press, so it can
            # never submit a form. Short fields (name, phone, city) are still typed key by key.
            await self._sleep(self.pacer.compose(len(text)) * 0.5)
            parts = re.findall(r"[^.!?\n]*(?:[.!?]+|\n+|$)", text)
            parts = [x for x in parts if x]
            k = max(1, min(3, len(parts)))
            size = -(-len(parts) // k)
            for i in range(0, len(parts), size):
                await self._send("Input.insertText", {"text": "".join(parts[i:i + size])})
                await self._sleep(random.uniform(0.3, 1.1))
            return
        for ch in text:
            if ch == "\n" and await self._js(self._IN_TEXTAREA):
                # A line break INSIDE a textarea. The rawKeyDown Enter below carries no text, so a textarea never got
                # it: every paragraph break was lost ("Hi Silverpeak team,I'm applying") and the pre-submit check held
                # 9 applications on . insertText puts the newline in and fires the input event React reads;
                # it is not a key press, so it can never submit a form.
                await self._send("Input.insertText", {"text": "\n"})
            elif ch in self._SPECIAL:
                await self._key(*self._SPECIAL[ch])
            else:
                kc = self._key_code(ch)
                await self._send("Input.dispatchKeyEvent", {"type": "keyDown", "key": ch, "text": ch,
                                                            "unmodifiedText": ch, **kc})
                await self._send("Input.dispatchKeyEvent", {"type": "keyUp", "key": ch, **kc})
            await self._sleep(self.pacer.keystroke())

    async def _clear_focused(self):
        """Select-all + Backspace — what a person does, and it fires real input events. On macOS a
        synthetic Cmd+A does NOTHING unless the key event carries the `selectAll` editing command (the
        shortcut normally goes through the OS menu). Without it this 'clear' deleted one character and
        the retyped value landed in the middle of the old one. Verified empty afterwards."""
        await self._send("Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": "a", "code": "KeyA",
                                                    "windowsVirtualKeyCode": 65, "modifiers": 4,
                                                    "commands": ["selectAll"]})
        await self._send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA",
                                                    "windowsVirtualKeyCode": 65, "modifiers": 4})
        await self._key("Backspace", "Backspace", 8)
        left = "(() => { const e = document.activeElement; return !!e && 'value' in e ? (e.value || '').length : 0; })()"
        if await self._js(left):
            await self._js("(() => { const e = document.activeElement; if (e && e.select) e.select(); })()")
            await self._key("Backspace", "Backspace", 8)
            if await self._js(left):
                raise FillError("could not clear the field — refusing to type into leftover text")

    # ------------------------------------------------------------------ field fillers
    async def fill_text(self, el_id, value):
        is_area = await self._js(f"document.getElementById({json.dumps(el_id)}).tagName === 'TEXTAREA'")
        text = str(value)
        if not is_area:
            # SAFETY: Enter in an <input> submits the whole form. A newline in an LLM-written answer,
            # typed into a text input, would submit a real application in the middle of a fill.
            text = re.sub(r"\s*[\r\n]+\s*", " ", text).strip()
        text = await self._fit_maxlength(f"document.getElementById({json.dumps(el_id)})", text, el_id)
        await self._click_id(el_id)
        if await self._js("document.activeElement && document.activeElement.id") != el_id:
            raise FillError(f"#{el_id}: did not take focus after click — refusing to type blind")
        if await self._js(f"(document.getElementById({json.dumps(el_id)}).value||'').length > 0"):
            await self._clear_focused()
        await self._type(text)
        await self._verify_typed(f"document.getElementById({json.dumps(el_id)})", text, f"#{el_id}")
        self.log.append((el_id, "type", f"{len(str(value))} chars"))

    async def fill_text_expr(self, expr, value, what):
        """fill_text for a control without an id."""
        text = str(value)
        if not await self._js(f"({expr}).tagName === 'TEXTAREA'"):
            text = re.sub(r"\s*[\r\n]+\s*", " ", text).strip()     # Enter in an <input> submits the form
        text = await self._fit_maxlength(expr, text, what)
        await self._click_node(expr, what)
        if not await self._js(f"document.activeElement === ({expr})"):
            raise FillError(f"{what}: did not take focus after click — refusing to type blind")
        if await self._js(f"(({expr}).value || '').length > 0"):
            await self._clear_focused()
        await self._type(text)
        await self._verify_typed(expr, text, what)
        self.log.append((what, "type", f"{len(str(value))} chars"))

    async def _fit_maxlength(self, expr, text, what):
        """Prose longer than the field's maxlength is shortened BEFORE typing (see _fit_to), and remembered in
        self.fitted so the answer itself is updated — the read-back check and the verifier then see one text.
        Only prose (8+ words): a phone, number, e-mail or link is never cut."""
        ml = await self._js(f"(() => {{ const e = {expr}; return e && e.maxLength > 0 ? e.maxLength : 0; }})()")
        if isinstance(ml, int) and 0 < ml < len(text) and len(text.split()) >= 8:
            # The model rewrites it to fit (same facts, whole sentences); a plain cut is the fallback. A cut alone
            # left Copperpeak's 255-character "Why are you interested..." ending mid-thought ("...and I'd like.").
            short = await asyncio.to_thread(g.shorten_to, text, ml) or _fit_to(text, ml)
            self.fitted[what.lstrip("#")] = short
            self.log.append((what, "fit", f"{len(text)} chars cut to {len(short)} (field limit {ml})"))
            return short
        return text

    async def _verify_typed(self, expr, text, what):
        """The value must be what was typed (formatting aside: phone masks add spaces/dashes, number fields add
        thousands separators). If another writer interleaved — a résumé autofill, a stale React re-render —
        clear and retype ONCE."""
        for attempt in range(2):
            got = await self._js(f"({expr}).value")
            if _same_typed(text, got):
                return
            if attempt == 0:
                self.log.append((what, "retype", f"value did not stick ({str(got)[:40]!r})"))
                await self._sleep(random.uniform(0.6, 1.2))
                if await self._js(f"document.activeElement !== ({expr})"):
                    raise FillError(f"{what}: lost focus — refusing to retype blind")
                await self._clear_focused()
                if (len(text) < self.PASTE_FROM and got and _digits(got) and _digits(text)
                        and sorted(_digits(got)) == sorted(_digits(text)) and _digits(got) != _digits(text)):
                    # Weekday AI (Workable) "14" typed key by key into a number box read back "41" twice:
                    # the box puts the caret back at the start after each key. Same digits, other order: the retry
                    # enters the whole value at once (like a paste) instead of typing it the same way again
                    await self._send("Input.insertText", {"text": text})
                else:
                    await self._type(text)
        raise FillError(f"{what}: value did not stick after a retype ({str(got)[:50]!r})")

    async def upload(self, el_id, path):
        path = os.path.abspath(path)
        if not os.path.exists(path):
            raise FillError(f"file missing: {path}")
        await self._sleep(self.pacer.upload())
        r = await self._send("Runtime.evaluate", {"expression": f"document.getElementById({json.dumps(el_id)})",
                                                  "returnByValue": False})
        oid = r.get("result", {}).get("objectId")
        if not oid:
            raise FillError(f"file input #{el_id} not found")
        await self._send("DOM.setFileInputFiles", {"files": [path], "objectId": oid})
        self.log.append((el_id, "upload", os.path.basename(path)))

    @staticmethod
    def _listbox_js(el_id):
        # the menu that belongs to THIS combobox — never a page-wide [role=option] search
        return (f"""(document.getElementById('react-select-' + {json.dumps(el_id)} + '-listbox') ||
                     document.getElementById((document.getElementById({json.dumps(el_id)}) || {{}}).getAttribute
                        ? document.getElementById({json.dumps(el_id)}).getAttribute('aria-controls') || '__none__' : '__none__'))""")

    async def _options_visible(self, el_id):
        return await self._js(f"""(() => {{ const lb = {self._listbox_js(el_id)};
            return JSON.stringify(lb ? [...lb.querySelectorAll('[role=option]')].map(o => {_OPT_TEXT_JS}(o)) : []); }})()""")

    async def _click_option(self, el_id, label):
        """Click the option whose text is EXACTLY `label`, inside THIS field's own listbox."""
        find = (f"""(() => {{ const want = {json.dumps(label)}; const lb = {self._listbox_js(el_id)}; if (!lb) return null;
                const o = [...lb.querySelectorAll('[role=option]')].find(x => {_OPT_TEXT_JS}(x) === want);
                if (!o) return null; o.scrollIntoView({{block: 'nearest'}}); const b = o.getBoundingClientRect();
                return {{x: b.left + b.width * (0.25 + Math.random() * 0.5), y: b.top + b.height / 2}}; }})()""")
        r = await self._js(find)
        if not r:
            return False
        # 'Software Engineer / Developer' was wanted, 'IT Support Specialist' landed: the
        # list moved between measuring and clicking. The point must still be ON the wanted option when clicked.
        for _ in range(4):
            await self._sleep(random.uniform(0.15, 0.4))
            ok = await self._js(f"""(() => {{ const e = document.elementFromPoint({r['x']}, {r['y']});
                const o = e && e.closest('[role=option]'); return !!o && {_OPT_TEXT_JS}(o) === {json.dumps(label)}; }})()""")
            if ok:
                await self._click_xy(r["x"], r["y"])
                return True
            r = await self._js(find)
            if not r:
                return False
        return False

    async def fill_select(self, el_id, label):
        """react-select: open the menu, and if the exact option is not already rendered, narrow
        the list by typing the start of the label (long lists like countries are virtualized)."""
        await self._sleep(self.pacer.think())
        await self._click_id(el_id)                       # opens the menu
        await self._sleep(random.uniform(0.3, 0.6))
        if not await self._click_option(el_id, label):
            words = label.split()
            probe = words[0] if words and len(words[0]) >= 3 else label[:6]
            await self._type(probe)
            await self._sleep(random.uniform(0.4, 0.8))
            if not await self._click_option(el_id, label):
                opts = json.loads(await self._options_visible(el_id) or "[]")
                await self._key("Escape", "Escape", 27)
                raise FillError(f"#{el_id}: option {label!r} not found (menu shows {opts[:6]})")
        self.log.append((el_id, "select", label))

    async def fill_autocomplete(self, el_id, query, target, wait=5.0):
        """Async location autocomplete: type the query, wait for THIS field's suggestions, click the one
        that matches `target` EXACTLY. Never 'the first suggestion' — for Hyderabad that is the wrong
        state, and several of the rest are in Pakistan."""
        await self._sleep(self.pacer.think())
        await self._click_id(el_id)
        await self._type(query)
        waited = 0.0
        while waited < wait:
            await self._sleep(0.4); waited += 0.4
            opts = json.loads(await self._options_visible(el_id) or "[]")
            if target in opts:
                await self._sleep(random.uniform(0.3, 0.8))       # a person reads the list first
                if await self._click_option(el_id, target):
                    self.log.append((el_id, "autocomplete", target))
                    return
        await self._key("Escape", "Escape", 27)
        raise FillError(f"#{el_id}: {target!r} not among suggestions {opts[:5]} — refusing to guess")

    async def fill_select_first_exact(self, el_id, candidates):
        """For a huge virtualized list: search the live list for each candidate in order and select the
        first that exists EXACTLY. Returns the label chosen. Never falls back to a near match."""
        for cand in candidates:
            await self._sleep(self.pacer.think())
            await self._click_id(el_id)
            await self._sleep(random.uniform(0.3, 0.6))
            if not await self._click_option(el_id, cand):          # not rendered yet: narrow the list
                await self._type(cand)
                hit = False
                for _ in range(15):                                   # results come from a slow search API:
                    await self._sleep(0.4)                            # up to ~6s (Coinbase/Swiftforge timed out
                    if await self._click_option(el_id, cand):         # at a single 1-2s look)
                        hit = True
                        break
                    # the list's own "Other" entry is "[00] Other - Not Listed"; an option that IS
                    # an "Other" entry (never a school name) counts as the "Other" candidate
                    if cand == "Other":
                        lab_ = await self._js(f"""(() => {{ const lb = {self._listbox_js(el_id)}; if (!lb) return null;
                            const o = [...lb.querySelectorAll('[role=option]')].map(x => {_OPT_TEXT_JS}(x))
                                .find(t => /^\\W*(\\[\\d+\\]\\s*)?others?\\b(\\s*[-–(:,]\\s*(not listed|school|university|college|institution)\\)?)?\\s*$/i.test(t));
                            return o || null; }})()""")
                        if lab_ and await self._click_option(el_id, lab_):
                            cand, hit = lab_, True
                            break
                if not hit:
                    await self._key("Escape", "Escape", 27)
                    await self._sleep(0.3)
                    await self._click_id(el_id); await self._clear_focused()   # clear the search text
                    await self._key("Escape", "Escape", 27)
                    continue
            self.log.append((el_id, "select-exact", cand))
            return cand
        raise FillError(f"#{el_id}: none of {candidates} exists exactly in the list — refusing to guess")

    async def group_kind(self, el_id):
        """'checkbox' / 'radio' if this field renders as a <fieldset> of inputs (Databricks renders a
        multi-select as checkboxes; Hightouch renders the same API type as a react-select)."""
        return await self._js(f"""(() => {{ const i = document.querySelector('input[name=' + CSS.escape({json.dumps(el_id)}) + ']');
            return i && (i.type === 'checkbox' || i.type === 'radio') ? i.type : null; }})()""")

    async def fill_group(self, el_id, labels):
        """Tick the checkbox/radio whose label text is EXACTLY each wanted label. Clicks the LABEL —
        the visible, clickable part; the input itself is often visually hidden by styling."""
        for lab in labels:
            await self._sleep(self.pacer.think())
            r = await self._js(f"""(() => {{ const norm = s => s.replace(/\\s+/g, ' ').replace(/\\s*\\*\\s*$/, '').trim();
              const want = norm({json.dumps(lab)});
              for (const i of document.querySelectorAll('input[name=' + CSS.escape({json.dumps(el_id)}) + ']')) {{
                const l = document.querySelector('label[for="' + CSS.escape(i.id) + '"]') || i.closest('label');
                const t = norm((l && l.textContent) || '');   // a required "*" can appear after the fact (Cresta)
                if (t === want) {{
                  if (i.checked) return {{already: true}};
                  (l || i).scrollIntoView({{block: 'center', behavior: 'instant'}});
                  const b = (l || i).getBoundingClientRect();
                  return {{x: b.left + Math.min(b.width, 40) * (0.3 + Math.random() * 0.4), y: b.top + b.height / 2, id: i.id}};
                }}
              }}
              return null; }})()""")
            if not r:
                raise FillError(f"#{el_id}: no option labelled exactly {lab!r}")
            if r.get("already"):
                continue
            await self._sleep(random.uniform(0.2, 0.45))
            ok = await self._js(f"""(() => {{ const h = document.elementFromPoint({r['x']}, {r['y']});
                const i = document.getElementById({json.dumps(r['id'])});
                const l = document.querySelector('label[for="' + CSS.escape({json.dumps(r['id'])}) + '"]');
                return !!h && (h === i || h === l || (l && l.contains(h))); }})()""")
            if not ok:
                raise FillError(f"#{el_id}: click point for {lab!r} would hit something else — refused")
            await self._click_xy(r["x"], r["y"])
            self.log.append((el_id, "tick", lab))

    async def fill_multi(self, el_id, labels):
        for lab in labels:
            await self.fill_select(el_id, lab)
        await self._key("Escape", "Escape", 27)            # close the menu that multi-selects leave open

    # ------------------------------------------------------------------ read-back
    async def read_back(self, ids, files=None):
        """ACTUAL values in the DOM right now. `files` maps a file field to the basename that was
        attached: after upload Greenhouse REMOVES the <input type=file> and renders the filename in
        a <p> chip instead, so the read-back looks for exactly that chip."""
        return json.loads(await self._js(f"""(() => {{ const out = {{}}; const files = {json.dumps(files or {})};
          const leaf = t => [...document.querySelectorAll('p,span,div,a')]
                              .some(x => x.children.length === 0 && x.textContent.trim() === t);
          for (const id of {json.dumps(ids)}) {{
            const e = document.getElementById(id);
            if (id in files) {{
              if (e && e.files && e.files[0]) {{ out[id] = e.files[0].name; continue; }}
              out[id] = leaf(files[id]) ? files[id] : '';
              continue;
            }}
            const grp = [...document.querySelectorAll('input[name=' + CSS.escape(id) + ']')]
                          .filter(i => i.type === 'checkbox' || i.type === 'radio');
            if (grp.length) {{                                    // checkbox / radio group
              const ticked = grp.filter(i => i.checked).map(i => {{
                const l = document.querySelector('label[for="' + CSS.escape(i.id) + '"]') || i.closest('label');
                return ((l && l.textContent) || '').replace(/\\s+/g, ' ').replace(/\\s*\\*\\s*$/, '').trim(); }});
              out[id] = grp[0].type === 'radio' ? (ticked[0] || '') : ticked;
              continue;
            }}
            if (!e) {{ out[id] = null; continue; }}
            if (e.getAttribute('role') === 'combobox') {{
              const ctl = e.closest('[class*="select__control"]') || e.closest('[class*="control"]');
              const multi = ctl ? [...ctl.querySelectorAll('[class*="multi-value__label"]')].map(x => x.textContent.trim()) : [];
              if (multi.length) {{ out[id] = multi; continue; }}
              const sv = ctl ? ctl.querySelector('[class*="single-value"],[class*="singleValue"]') : null;
              out[id] = sv ? sv.textContent.trim() : '';
              continue;
            }}
            out[id] = e.value || '';
          }}
          return JSON.stringify(out); }})()"""))

    # ------------------------------------------------------------------ discovery (conditionals / DOM-only)
    async def discover(self, known):
        """Visible, fillable fields NOT in `known` — e.g. hispanic_ethnicity (DOM-only) or race
        (revealed once hispanic_ethnicity is answered). Returns [{id, label, kind, required}]."""
        return json.loads(await self._js(f"""(() => {{ const known = new Set({json.dumps(list(known))});
          const out = [];
          for (const e of document.querySelectorAll('input,textarea')) {{
            if (!e.id || known.has(e.id) || !e.getClientRects().length) continue;
            const t = (e.type || '').toLowerCase();
            if (['hidden','submit','button','checkbox','radio','search'].includes(t)) continue;
            if (e.closest('[aria-hidden="true"]')) continue;
            const lab = document.getElementById(e.id + '-label') || document.querySelector('label[for="' + e.id + '"]');
            const text = lab ? lab.textContent.trim() : (e.getAttribute('aria-label') || '');
            if (!text) continue;
            const ctl = e.closest('[class*="select__control"]') || e.closest('[class*="control"]');
            const multi = !!(ctl && (ctl.querySelector('[class*="value-container--is-multi"]') || ctl.querySelector('[class*="multi-value"]')));
            out.push({{id: e.id, label: text.replace(/\\*\\s*$/, '').trim(),
                       kind: e.getAttribute('role') === 'combobox' ? (multi ? 'multiselect' : 'select') : (e.tagName === 'TEXTAREA' ? 'textarea' : 'text'),
                       required: /\\*\\s*$/.test(text) || e.required || e.getAttribute('aria-required') === 'true'}});
          }}
          return JSON.stringify(out); }})()"""))

    async def options_for(self, el_id):
        """Open a select, read every option label, close it."""
        await self._click_id(el_id)
        await self._sleep(random.uniform(0.3, 0.6))
        opts = json.loads(await self._options_visible(el_id) or "[]")
        await self._key("Escape", "Escape", 27)
        await self._sleep(0.2)
        return opts

    # ------------------------------------------------------------------ platform hooks used by fill_posting
    def form_url(self, meta, url):
        # the API's absolute_url is the company's own careers page for custom domains, which
        # redirects the board away — navigate to where the form actually renders
        return g.fill_url(meta["token"], meta["job_id"], meta["url"] or url)

    async def present_in_order(self, names):
        """The subset of `names` rendered on the page right now, in document order."""
        return json.loads(await self._js(f"""JSON.stringify({json.dumps(names)}
            .map(n => [n, document.getElementById(n)]).filter(p => p[1] && p[1].getClientRects().length)
            .sort((a, b) => a[1].compareDocumentPosition(b[1]) & 2 ? 1 : -1).map(p => p[0]))"""))

    async def fill_field(self, fld, a):
        if fld.type == "input_file":
            await self.upload(fld.name, a.value)
        elif fld.is_select and await self.group_kind(fld.name):   # checkboxes / radios — BEFORE the
            await self.fill_group(fld.name, a.value if isinstance(a.value, list) else [a.value])  # dropdown paths
        elif fld.is_multi:
            await self.fill_multi(fld.name, a.value if isinstance(a.value, list) else [a.value])
        elif fld.is_select and a.alternatives:          # huge virtualized list (e.g. schools)
            a.value = await self.fill_select_first_exact(fld.name, a.alternatives)
        elif fld.is_select and not fld.options:        # async autocomplete (location)
            await self.fill_autocomplete(fld.name, str(a.value).split(",")[0].strip(), str(a.value))
        elif fld.is_select:
            await self.fill_select(fld.name, a.value if not isinstance(a.value, list) else a.value[0])
        else:
            if fld.type == "textarea":
                await self._sleep(self.pacer.compose(len(str(a.value))))
            await self.fill_text(fld.name, a.value)

    async def discover_fields(self, known):
        """DOM-only fields as g.Field — e.g. hispanic_ethnicity (absent from the API) or race (revealed once
        hispanic_ethnicity is answered)."""
        out = []
        for d in await self.discover(known):
            opts = await self.options_for(d["id"]) if d["kind"] in ("select", "multiselect") else []
            out.append(g.Field(name=d["id"], label=d["label"],
                               type={"select": "multi_value_single_select", "multiselect": "multi_value_multi_select",
                                     "textarea": "textarea"}.get(d["kind"], "input_text"),
                               required=bool(d["required"]), options=opts,
                               section="eeo" if re.search(r"gender|race|ethnic|ethincit|hispanic|latin|veteran|disab|sexual|orientation|lgbtq",
                                                          d["label"], re.I) else "question"))
        # Checkboxes discover skips on purpose, but two families matter: the employment section's "Current
        # role" (name current-role-N; unticked, the section demands an end date the current job lacks) and
        # Greenhouse's GDPR consents (gdpr_*; Datadog REQUIRES gdpr_demographic_data_consent_given — the
        # submit bounced with "Please accept the terms to proceed").
        for cb in json.loads(await self._js(f"""JSON.stringify([...document.querySelectorAll('input[type=checkbox]')]
                .filter(i => /^(current-role-\\d+|gdpr_\\w+)$/.test(i.name) && i.getClientRects().length
                             && !{json.dumps(sorted(known))}.includes(i.name))
                .map(i => ({{name: i.name, required: i.required || i.getAttribute('aria-required') === 'true',
                            label: ((document.querySelector('label[for="' + CSS.escape(i.id) + '"]') || i.closest('label') || {{}}).textContent || '').trim()}})))""")):
            if cb["name"] not in {x.name for x in out}:
                full = re.sub(r"\s+", " ", cb["label"] or "").strip()      # fill_group compares whitespace-normalized
                lab = re.sub(r"\s*\*\s*$", "", full or cb["name"])         # text (Riverstack's label had line breaks)
                out.append(g.Field(name=cb["name"], label=lab, type="multi_value_multi_select",
                                   required=bool(cb["required"]), options=[lab], section="question"))
        return out

    async def read_fields(self, fields, files):
        return await self.read_back([x.name for x in fields], files=files)

    # ------------------------------------------------------------------ hand-off (the candidate submits)
    async def handoff_release(self, notes):
        """Hand the filled form to the candidate (the candidate's request): the submit guard lets THE CANDIDATE'S click
        through from now on, and a small note says what still needs the candidate. A CAPTCHA on the form is the candidate's to solve —
        never automated; nothing here clicks Submit."""
        await self._js("window.__fpAllow = 1e9")
        msg = "Filled by your job pipeline. Check the answers, solve the CAPTCHA if one appears, then press the form's own button."
        if notes:
            msg += " Needs you: " + " | ".join(n[:90] for n in notes[:6])
        await self._js(f"""(() => {{ let d = document.getElementById('__fp_handoff'); if (d) d.remove();
            d = document.createElement('div'); d.id = '__fp_handoff';
            d.style.cssText = 'position:fixed;right:12px;bottom:12px;max-width:380px;z-index:2147483647;background:#fff8d6;'
              + 'color:#222;border:1px solid #c9a400;border-radius:8px;padding:10px 28px 10px 12px;font:13px/1.4 system-ui;'
              + 'box-shadow:0 2px 8px rgba(0,0,0,.2)';
            d.textContent = {json.dumps(msg)};
            const x = document.createElement('span'); x.textContent = '×';
            x.style.cssText = 'position:absolute;right:8px;top:4px;cursor:pointer;font-size:16px';
            x.onclick = () => d.remove(); d.appendChild(x); document.body.appendChild(d); return true; }})()""")

    async def handoff_state(self):
        """'confirmed' | 'duplicate' | 'open' — a passive look at the page while the candidate finishes it."""
        return await self._js("""(() => {
          const t = (document.body.innerText || '').slice(0, 80000);
          const submitShown = [...document.querySelectorAll('button,input[type=submit]')].some(b => b.getClientRects().length
            && SUBMIT_RX.test((b.textContent || b.value || '').trim()));
          const success = /thank you for (applying|your (application|interest))|thanks for applying|application (has been |was )?(successfully )?(submitted|received|sent)|we'?ve received your application/i.test(t);
          if (CONFIRM_URL.test(location.href) || (success && !submitShown)) return 'confirmed';
          if (/already (been )?(submitted|applied)|received your previous application|you have already applied/i.test(t)) return 'duplicate';
          return 'open'; })()""".replace("SUBMIT_RX", self._submit_rx())
                              .replace("CONFIRM_URL", f"new RegExp({json.dumps(self.CONFIRM_URL_RE)}, 'i')"))

    # ------------------------------------------------------------------ submit (guarded)
    async def _submit_rect(self):
        """The FINAL submit control, found by its anchored text and never by type=submit (on Ashby that
        would find 'Upload file' first). The last match wins: the real submit sits at the bottom."""
        found = await self._js("""(() => {
          const b = [...document.querySelectorAll('button,input[type=submit]')].filter(x => x.getClientRects().length)
            .filter(x => SUBMIT_RX.test((x.textContent || x.value || '').trim())).pop();
          if (!b) return null; b.scrollIntoView({block: 'center', behavior: 'instant'}); return true; })()""".replace("SUBMIT_RX", self._submit_rx()))
        if not found:
            return None
        await self._sleep(0.35)
        return await self._js("""(() => {
          const b = [...document.querySelectorAll('button,input[type=submit]')].filter(x => x.getClientRects().length)
            .filter(x => SUBMIT_RX.test((x.textContent || x.value || '').trim())).pop();
          const r = b.getBoundingClientRect(); return {x: r.left + r.width * (0.35 + Math.random() * 0.3),
            y: r.top + r.height / 2, text: (b.textContent || b.value || '').trim().slice(0, 40)}; })()""".replace("SUBMIT_RX", self._submit_rx()))

    async def _click_submit_once(self):
        """Open the guard's window and click Submit exactly once. The window is closed by
        _submit_and_wait once the outcome is known — NOT after a fixed second: Lever runs its hCaptcha
        check after the click and only then submits the form, asynchronously; a 1-second window would
        have swallowed Lever's own genuine submission."""
        r = await self._submit_rect()
        if not r:
            raise FillError("no Submit control found")
        await self._sleep(random.uniform(0.3, 0.6))
        r = await self._submit_rect()            # re-measure after the scroll settles
        # the point must land on Submit itself; if a banner / widget covers the random point, try other points
        # across the button (left to right, shuffled) before refusing
        pt = await self._js(f"""(() => {{
            const b = [...document.querySelectorAll('button,input[type=submit]')].filter(x => x.getClientRects().length)
              .filter(x => SUBMIT_RX.test((x.textContent || x.value || '').trim())).pop();
            if (!b) return null;
            const R = b.getBoundingClientRect();
            const ok = (x, y) => {{ const h = document.elementFromPoint(x, y); const c = h && h.closest('button,input[type=submit]');
                                    return !!c && c === b; }};
            if (ok({r['x']}, {r['y']})) return {{x: {r['x']}, y: {r['y']}}};
            const fs = [0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8].sort(() => Math.random() - 0.5);
            for (const f of fs) {{ const x = R.left + R.width * f, y = R.top + R.height / 2; if (ok(x, y)) return {{x, y}}; }}
            return null; }})()""".replace("SUBMIT_RX", self._submit_rx()))
        hit = bool(pt)
        if pt:
            r = dict(r, x=pt["x"], y=pt["y"])
        if not hit:
            raise FillError("Submit click point would not hit the Submit control — refused")
        await self._js("window.__fpAllow = 1")
        await self._click_xy(r["x"], r["y"])

    async def _submit_and_wait(self, **kw):
        try:
            await self._click_submit_once()
            return await self._outcome(**kw)
        finally:
            try:
                await self._js("window.__fpAllow = 0")   # window closes whatever happens
            except FillError:
                pass                                      # the page navigated away (Lever -> /thanks)

    async def _outcome(self, timeout=30.0, after_code=False):
        """Poll for what the page did after Submit. Returns (state, detail). With after_code=True the
        code prompt's text is expected to linger while Greenhouse processes, so it is NOT terminal:
        only a confirmation, an explicit code rejection, or the timeout ends the wait."""
        waited = 0.0
        while waited < timeout:
            await self._sleep(0.6); waited += 0.6
            try:
                st = json.loads(await self._js("""JSON.stringify((() => {
                  const t = (document.body.innerText || '').slice(0, 80000);   // long forms: the prompt sits at the bottom
                  const errs = [...document.querySelectorAll('[role=alert],[class*="error"],[aria-invalid=true]')]
                    .filter(e => e.getClientRects().length && (e.textContent || '').trim()).map(e => e.textContent.trim().slice(0, 200));
                  // Success TEXT alone is not proof: a form's own intro can say "thank you for your interest".
                  // It counts only once the Submit control is gone (Ashby swaps the form for a banner) —
                  // or the URL moved to a confirmation page (Greenhouse /confirmation, Lever /thanks).
                  const submitShown = [...document.querySelectorAll('button,input[type=submit]')].some(b => b.getClientRects().length
                    && SUBMIT_RX.test((b.textContent || b.value || '').trim()));
                  // an Ashby page: "Application Success · Thank you for submitting your application!" was
                  // missed (recorded as unknown although it was sent)
                  const success = /thank you for (applying|your (application|interest)|submitting( your application)?)|thanks for (applying|submitting)|application (has been |was )?(successfully )?(submitted|received|sent)|application success|we'?ve received your application/i.test(t);
                  const shown = e => { for (let x = e, k = 0; x && k < 6; x = x.parentElement, k++) {
                      const cs = getComputedStyle(x); if (cs.visibility === 'hidden' || cs.display === 'none' || cs.opacity === '0') return false; }
                    return e.getBoundingClientRect().height > 150; };
                  return {url: location.href, t,
                    confirmed: CONFIRM_URL.test(location.href) || (success && !submitShown),
                    duplicate: /already (been )?(submitted|applied)|received your previous application|you have already applied/i.test(t),
                    captcha: [...document.querySelectorAll('iframe')].some(f => /hcaptcha|recaptcha/i.test(f.src || '')
                      && /challenge|bframe/i.test((f.src || '') + ' ' + (f.title || '')) && shown(f)),
                    gate: /security code|verification code|enter the code|code (we )?(sent|was sent)|copy and paste this code/i.test(t)
                      || [...document.querySelectorAll('input[id^="security-input"], input[name^="security-input"]')].some(e => e.getClientRects().length),
                    spam: /possible spam|flagged as spam/i.test(t),
                    badcode: /(incorrect|invalid|wrong|expired) (security |verification )?code|code (is )?(incorrect|invalid|expired)/i.test(t),
                    errs: errs.slice(0, 4)}; })())""".replace("SUBMIT_RX", self._submit_rx())
                                     .replace("CONFIRM_URL", f"new RegExp({json.dumps(self.CONFIRM_URL_RE)}, 'i')")))
            except FillError:
                continue        # mid-navigation; the next poll sees the new document
            if st["confirmed"]:
                return "confirmed", st["url"]
            if st["duplicate"]:
                return "duplicate", "the ATS says this application was already submitted"
            if st["spam"]:
                return "spam", "flagged as possible spam"      # recorded; never resubmitted to get past it
            if st["captcha"]:
                return "captcha", "a CAPTCHA challenge appeared — not solved by automation"
            if after_code:
                if st["badcode"]:
                    return "bad_code", "Greenhouse rejected the code"
                continue                     # prompt text lingers while processing — keep waiting
            if st["gate"]:
                return "gate", st["url"]
            if st["errs"] and waited > 4:
                return "errors", "; ".join(st["errs"])[:400]
        # record what the page actually showed, so an unknown can be diagnosed (Shield AI / Sunworks on Lever)
        try:
            diag = json.loads(await self._js("""JSON.stringify({url: location.href, title: document.title.slice(0, 80),
                text: (document.body.innerText || '').replace(/\\s+/g, ' ').slice(0, 300),
                captchaFrames: [...document.querySelectorAll('iframe')].filter(f => /captcha/i.test(f.src || '')).length,
                // a Workable form once stayed on /apply/ with no error and no captcha: also record the visible
                // frames' hosts (a Cloudflare challenge has no "captcha" in its src), the Submit button's state and
                // the END of the page, where a late validation message or a challenge sits
                frames: [...document.querySelectorAll('iframe')].filter(f => f.getClientRects().length)
                  .map(f => { try { return new URL(f.src).host } catch (e) { return '' } }).filter(Boolean).slice(0, 4),
                submit: [...document.querySelectorAll('button,input[type=submit]')].filter(b => b.getClientRects().length
                  && SUBMIT_RX.test((b.textContent || b.value || '').trim()))
                  .map(b => b.disabled || b.getAttribute('aria-disabled') === 'true' ? 'disabled' : 'shown').join(',') || 'gone',
                tail: (document.body.innerText || '').replace(/\\s+/g, ' ').slice(-200)})""".replace("SUBMIT_RX", self._submit_rx())))
        except Exception:
            diag = {}
        # Lumenpeak (Ashby) the banner can land just after the last poll; Submit gone + success text at the
        # end of the page is the same proof the poll uses
        if diag.get("submit") == "gone" and re.search(
                r"thank you for (applying|submitting( your application)?|your application)|thanks for (applying|submitting)|"
                r"application success|application (has been |was )?(successfully )?(submitted|received|sent)|"
                r"we'?ve received your application", f"{diag.get('text', '')} {diag.get('tail', '')}", re.I):
            return "confirmed", diag.get("url", "")
        if (re.search(r"jobs\.lever\.co/.+/apply/?$", diag.get("url", "")) and diag.get("captchaFrames")
                and "SUBMIT YOUR APPLICATION" in diag.get("text", "").upper()):
            # a successful Lever submit always navigates to /thanks; still on the form = never sent
            return "captcha", ("hCaptcha did not clear — still on the application form after %ds, NOT submitted "
                               "(never solved by automation)" % int(timeout))
        return "unknown", (f"no confirmation within {int(timeout)}s — page: {diag.get('url', '?')[:100]} | "
                           f"title {diag.get('title', '')!r} | captcha iframes {diag.get('captchaFrames', '?')} | "
                           f"frames {diag.get('frames', '?')} | submit button {diag.get('submit', '?')} | "
                           f"end of page {diag.get('tail', '')!r} | text {diag.get('text', '')[:200]!r}")

    async def _enter_code(self, code):
        """Type the emailed code into the OTP box(es). Prefers the cluster of single-character boxes
        Greenhouse renders (maxlength 1); never anything phone/country related — "country code"
        matched the old /code/ pattern and would have swallowed the first character."""
        found = json.loads(await self._js("""JSON.stringify((() => {
          const vis = e => e.getClientRects().length && !['hidden','file','checkbox','radio','submit','button'].includes(e.type);
          const bad = e => /country|phone|tel|dial|search|zip|postal|post.?code|area/i.test((e.id||'')+(e.name||'')+(e.getAttribute('aria-label')||'')+(e.placeholder||'')+(e.type||''))
                           || e.getAttribute('role') === 'combobox' || !!e.closest('[class*="phone"],[class*="iti"]');
          const all = [...document.querySelectorAll('input')].filter(e => vis(e) && !bad(e));
          let boxes = all.filter(e => e.maxLength === 1);
          let how = 'maxlength-1 boxes';
          if (boxes.length < 4) {
            boxes = all.filter(e => /security|otp|verif|one.?time|\\bcode\\b/i.test((e.id||'')+' '+(e.name||'')+' '+
                        (e.getAttribute('aria-label')||'')+' '+(e.placeholder||'')+' '+(e.autocomplete||'')));
            how = 'single code input';
          }
          return {how, boxes: boxes.map(e => { e.scrollIntoView({block:'center', behavior:'instant'}); const r = e.getBoundingClientRect();
            return {x: r.left + r.width/2, y: r.top + r.height/2, id: e.id || '', max: e.maxLength,
                    label: (e.getAttribute('aria-label') || e.placeholder || '').slice(0, 30)}; })};
        })())"""))
        boxes = found["boxes"]
        self.log.append(("<email-code>", "found", f"{len(boxes)} box(es) via {found['how']}: {[b['label'] or b['id'] for b in boxes][:8]}"))
        if not boxes:
            raise FillError("code prompt shown but no code input found")
        await self._sleep(0.4)
        if len(boxes) == 1:
            await self._click_xy(boxes[0]["x"], boxes[0]["y"]); await self._type(code)
        else:
            if len(boxes) < len(code):
                raise FillError(f"{len(boxes)} code boxes for a {len(code)}-char code — refusing to enter a partial code")
            for b, ch in zip(boxes, code):
                await self._click_xy(b["x"], b["y"]); await self._type(ch)
        self.log.append(("<email-code>", "typed", f"{len(code)} chars into {len(boxes)} box(es)"))

    async def submit(self, company, fetch_code):
        """Click Submit ONCE; if Greenhouse emails a code, fetch THIS company's fresh code, enter it,
        and click Submit a second (expected) time. Never retries blind: an unconfirmed outcome is
        reported, not re-clicked, because it may already have gone through."""
        if not self.allow_submit:
            raise FillError("submit() refused: filler is in FILL-ONLY mode")
        global SUBMIT_STARTED
        SUBMIT_STARTED = True          # from here on a failure must NEVER lead to a blind retry
        from datetime import datetime, timezone
        clicked_at = datetime.now(timezone.utc)
        state, detail = await self._submit_and_wait()
        if state == "gate":
            code = None
            for _ in range(12):                       # up to ~60s for the email to land
                code = await asyncio.to_thread(fetch_code, company, clicked_at)
                if code:
                    break
                await self._sleep(5)
            if not code:
                return {"state": "gate_no_code", "detail": f"no fresh code for {company} after ~60s"}
            await self._sleep(random.uniform(1.5, 3.5))   # a person switching to their inbox and back
            await self._enter_code(code)
            await self._sleep(random.uniform(0.8, 1.6))
            state, detail = await self._submit_and_wait(timeout=40.0, after_code=True)
            detail = f"email code accepted -> {detail}" if state == "confirmed" else detail
        return {"state": state, "detail": detail}


class AshbyFiller(GreenhouseFiller):
    """Ashby (jobs.ashbyhq.com). Every question renders inside [data-field-path="<API path>"], so the API
    path is the join key for EVERY type — including the id-less ones (Location, Date, Yes/No) that the
    id-based Greenhouse lookups cannot reach. From inspecting 8 live forms:
      text/email/tel/url/number/textarea   <input|textarea id=path>
      File              <input type=file id=path>; the 'Upload File' button beside it opens a native dialog
      Boolean           two <button data-option="yes|no" aria-pressed> + a hidden checkbox name=path
      ValueSelect       radios when there are few options, a combobox dropdown when many (9/12/164 seen)
      MultiValueSelect  checkboxes, each labelled by <label for=id>
      Location          async autocomplete combobox;  Date: react-datepicker text input
      EEOC survey, custom diversity survey and the data-consent box are DOM-ONLY (not in the API form)
      EVERY button is type=submit and there is NO <form>: only the text-based click guard protects Submit."""
    READY_JS = ("!!document.querySelector('[data-field-path]') && [...document.querySelectorAll('button')]"
                ".some(b => /^\\s*submit(\\s+(your\\s+)?application)?\\s*$/i.test((b.textContent || '').trim()))")

    @staticmethod
    def _box(path):
        """JS expression: the field's container."""
        return f"""document.querySelector('[data-field-path="' + CSS.escape({json.dumps(path)}) + '"]')"""

    def form_url(self, meta, url):
        return f"https://jobs.ashbyhq.com/{meta['token']}/{meta['job_id']}/application"

    async def open(self, url):
        await super().open(url)
        # a "Cookie consent" dialog (Accept All / Necessary Only) at the
        # bottom covered the right part of Submit, so the click-point check refused, every round. The privacy-
        # preserving choice, as on Workable: "Necessary Only".
        await WorkableFiller._decline_cookies(self)

    async def present_in_order(self, names):
        return json.loads(await self._js(f"""JSON.stringify({json.dumps(names)}
            .map(n => [n, document.querySelector('[data-field-path="' + CSS.escape(n) + '"]')])
            .filter(p => p[1] && p[1].getClientRects().length)
            .sort((a, b) => a[1].compareDocumentPosition(b[1]) & 2 ? 1 : -1).map(p => p[0]))"""))

    async def widget(self, path):
        """How this field actually rendered — decided from the DOM, not the API type (a ValueSelect is
        radios with few options and a dropdown with many)."""
        return await self._js(f"""(() => {{ const b = {self._box(path)}; if (!b) return null;
            const e = document.getElementById({json.dumps(path)});
            if (b.querySelector('button[data-option]')) return 'boolean';
            if (e && e.tagName === 'TEXTAREA') return 'textarea';
            if (e && e.tagName === 'INPUT' && e.type === 'file') return 'file';
            if (e && e.tagName === 'INPUT' && !['radio', 'checkbox', 'hidden'].includes(e.type)) return 'text';
            if (b.querySelector('.react-datepicker__input-container input')) return 'date';
            if (b.querySelector('[role=combobox]')) return 'combobox';
            if (b.querySelector('input[type=checkbox]')) return 'checkbox';
            if ([...b.querySelectorAll('input[type=radio]')].some(i => i.name !== 'communicationConsent')) return 'radio';
            return 'unknown'; }})()""")

    async def fill_field(self, fld, a):
        w, v = await self.widget(fld.name), a.value
        if w == "file":
            await self.upload(fld.name, v)
        elif w in ("text", "textarea"):
            if w == "textarea":
                await self._sleep(self.pacer.compose(len(str(v))))
            await self.fill_text(fld.name, v)
            await self._sms_opt_out(fld.name)
        elif w == "boolean":
            await self.fill_boolean(fld.name, v)
        elif w in ("radio", "checkbox"):
            await self.fill_choice(fld.name, v if isinstance(v, list) else [v])
        elif w == "combobox":
            for target in (v if isinstance(v, list) else [v]):
                target = str(target)
                if fld.kind == "location":
                    try:
                        await self.fill_combo(fld.name, target.split(",")[0].strip(), target, wait=8.0)
                    except FillError as e:
                        if "India" not in str(e):
                            raise
                        # the same city under its other name ("Bangalore, Karnataka, India") before the country
                        city_ = target.split(",")[0].strip()
                        alt = {"Bengaluru": "Bangalore", "Bangalore": "Bengaluru"}.get(city_)
                        done_ = False
                        if alt:
                            try:
                                await self.fill_combo(fld.name, alt, alt + target[len(city_):], wait=8.0)
                                a.value, done_ = alt + target[len(city_):], True
                            except FillError:
                                pass
                        if not done_:
                            # a country-level list ("India", "British Indian Ocean Territory"): the exact country
                            await self.fill_combo(fld.name, "India", "India", wait=6.0)
                            a.value = "India"
                else:
                    first = target.split()[0] if target.split() else target
                    await self.fill_combo(fld.name, first if len(first) >= 3 else target[:6], target)
        elif w == "date":
            await self.fill_date(fld.name, v)
        else:
            raise FillError(f"{fld.name}: widget {w!r} is not supported")

    # ---- widgets ---------------------------------------------------------------------------
    async def fill_boolean(self, path, value):
        v = str(value[0] if isinstance(value, list) else value).strip().lower()
        want = "yes" if re.match(r"yes\b", v) else "no" if re.match(r"no\b", v) else None
        if not want:
            raise FillError(f"{path}: {value!r} is not a Yes/No answer")
        btn = f"""{self._box(path)}.querySelector('button[data-option="{want}"]')"""
        await self._sleep(self.pacer.think())
        if await self._js(f"(() => {{ const b = {btn}; return b ? b.getAttribute('aria-pressed') : null; }})()") == "true":
            return
        await self._click_node(btn, f"{path} [{want}]")
        self.log.append((path, "yes/no", want))

    def _choice_js(self, path, label):
        """JS: the <label> of the radio/checkbox whose text is EXACTLY `label` (whitespace-normalized)."""
        want = re.sub(r"\s+", " ", str(label)).strip()
        return f"""(() => {{ const want = {json.dumps(want)}; const b = {self._box(path)}; if (!b) return null;
            for (const i of b.querySelectorAll('input[type=radio], input[type=checkbox]')) {{
              if (i.name === 'communicationConsent') continue;
              const l = document.querySelector('label[for="' + CSS.escape(i.id) + '"]');
              if (l && l.textContent.replace(/\\s+/g, ' ').trim() === want) return l;
            }}
            return null; }})()"""

    async def fill_choice(self, path, labels):
        for lab in labels:
            expr = self._choice_js(path, lab)
            state = await self._js(f"(() => {{ const l = {expr}; const i = l && document.getElementById(l.htmlFor); "
                                   f"return i ? i.checked : null; }})()")
            if state is None:
                raise FillError(f"{path}: no option labelled exactly {str(lab)[:60]!r}")
            if state:
                continue
            await self._sleep(self.pacer.think())
            await self._click_node(expr, f"{path} option {str(lab)[:30]!r}")
            self.log.append((path, "tick", str(lab)[:60]))

    def _listbox_of(self, path):
        """JS: the listbox that belongs to THIS field's combobox (aria-controls), else — only while the
        combobox has focus — the single visible listbox."""
        return f"""(() => {{ const b = {self._box(path)}; const i = b && b.querySelector('[role=combobox]'); if (!i) return null;
            const c = i.getAttribute('aria-controls'); const lb = c && document.getElementById(c); if (lb) return lb;
            const vis = [...document.querySelectorAll('[role=listbox]')].filter(e => e.getClientRects().length);
            return (vis.length === 1 && document.activeElement === i) ? vis[0] : null; }})()"""

    async def _combo_opts(self, path):
        return json.loads(await self._js(f"""(() => {{ const lb = {self._listbox_of(path)};
            return JSON.stringify(lb ? [...lb.querySelectorAll('[role=option]')].map(o => {_OPT_TEXT_JS}(o)) : []); }})()""") or "[]")

    async def fill_combo(self, path, query, target, wait=4.0):
        """Type to narrow, then click the option whose text is EXACTLY `target` — in this field's own
        listbox. Never 'the first suggestion' ('Hyderabad' also returns 'Hyderabad, Sindh, Pakistan')."""
        inp = f"{self._box(path)}.querySelector('[role=combobox]')"
        await self._sleep(self.pacer.think())
        await self._click_node(inp, f"{path} combobox")
        if not await self._js(f"document.activeElement === {inp}"):
            raise FillError(f"{path}: combobox did not take focus — refusing to type blind")
        opts = []
        for attempt, q in enumerate([query] + ([target] if target != query else [])):
            if attempt or await self._js(f"({inp}.value || '').length > 0"):
                await self._clear_focused()
            await self._type(q)
            waited = 0.0
            while waited < wait:
                await self._sleep(0.4); waited += 0.4
                opts = await self._combo_opts(path)
                if target in opts:
                    await self._sleep(random.uniform(0.3, 0.8))          # a person reads the list first
                    opt = f"""(() => {{ const lb = {self._listbox_of(path)}; return lb ? [...lb.querySelectorAll('[role=option]')]
                              .find(o => {_OPT_TEXT_JS}(o) === {json.dumps(target)}) || null : null; }})()"""
                    await self._click_node(opt, f"{path} option {target[:30]!r}", block="nearest")
                    await self._sleep(0.4)
                    self.log.append((path, "combo", target))
                    return
        await self._key("Escape", "Escape", 27)
        raise FillError(f"{path}: {target!r} not among {opts[:6]} — refusing to guess")

    async def fill_date(self, path, iso):
        """react-datepicker takes a typed MM/DD/YYYY. Verified by the day the calendar marks SELECTED
        (its aria-label names weekday, month, day and year) — a mis-parsed date fails loudly."""
        from datetime import datetime as _dt
        d = _dt.strptime(str(iso).strip()[:10], "%Y-%m-%d")
        typed = d.strftime("%m/%d/%Y")
        inp = f"{self._box(path)}.querySelector('.react-datepicker__input-container input')"
        await self._sleep(self.pacer.think())
        await self._click_node(inp, f"{path} date")
        if not await self._js(f"document.activeElement === {inp}"):
            raise FillError(f"{path}: date input did not take focus")
        if await self._js(f"({inp}.value || '').length > 0"):
            await self._clear_focused()
        await self._type(typed)
        await self._sleep(random.uniform(0.4, 0.8))
        sel = await self._js("(() => { const s = document.querySelector('.react-datepicker__day--selected');"
                             " return s ? s.getAttribute('aria-label') : null; })()")
        await self._key("Escape", "Escape", 27)
        if not (sel and d.strftime("%B") in sel and str(d.year) in sel and re.search(rf"\b{d.day}(st|nd|rd|th)\b", sel)):
            raise FillError(f"{path}: date picker did not take {typed} (calendar shows {sel!r})")
        self.log.append((path, "date", typed))

    async def _sms_opt_out(self, path):
        """Some phone fields carry an SMS-updates consent pair (name=communicationConsent). Optional, but
        left unanswered it reads as an unfinished form: answer it with the privacy-preserving No."""
        lab = f"""(() => {{ const b = {self._box(path)}; const i = b && b.querySelector('input[name=communicationConsent][value=notGiven]');
                   return i ? (i.closest('label') || null) : null; }})()"""
        st = await self._js(f"(() => {{ const l = {lab}; const i = l && l.querySelector('input'); return i ? i.checked : null; }})()")
        if st is None or st:
            return
        await self._sleep(self.pacer.think())
        await self._click_node(lab, "SMS updates: No")
        self.log.append((path, "sms-consent", "declined text-message updates"))

    async def _combo_all_options(self, path):
        """Open a dropdown with its toggle button, read every option, close it (for DOM-only dropdowns)."""
        tog = f"(() => {{ const i = {self._box(path)}.querySelector('[role=combobox]'); return i && i.parentElement.querySelector('button'); }})()"
        await self._click_node(tog, f"{path} dropdown toggle")
        await self._sleep(random.uniform(0.5, 0.9))
        opts = await self._combo_opts(path)
        await self._key("Escape", "Escape", 27)
        await self._sleep(0.3)
        return opts

    # ---- discovery / read-back --------------------------------------------------------------
    async def discover_fields(self, known):
        """Visible [data-field-path] containers NOT in the API form: the EEOC survey, custom diversity
        surveys, the data-consent box. An empty label (the consent box) falls back to its description."""
        raw = json.loads(await self._js(f"""(() => {{ const known = new Set({json.dumps(sorted(known))}); const out = [];
          const lab = i => {{ const x = document.querySelector('label[for="' + CSS.escape(i.id) + '"]');
                              return x ? x.textContent.replace(/\\s+/g, ' ').trim() : ''; }};
          for (const b of document.querySelectorAll('[data-field-path]')) {{
            const p = b.getAttribute('data-field-path');
            if (known.has(p) || !b.getClientRects().length) continue;
            const l = b.querySelector('label');
            const desc = ((b.querySelector('[class*="description"]') || {{}}).textContent || '').replace(/\\s+/g, ' ').trim();
            const e = document.getElementById(p);
            let kind = 'unknown', options = [];
            if (b.querySelector('button[data-option]')) {{ kind = 'boolean'; options = ['Yes', 'No']; }}
            else if (e && e.tagName === 'TEXTAREA') kind = 'textarea';
            else if (e && e.tagName === 'INPUT' && e.type === 'file') kind = 'file';
            else if (e && e.tagName === 'INPUT' && !['radio', 'checkbox', 'hidden'].includes(e.type)) kind = 'text';
            else if (b.querySelector('.react-datepicker__input-container input')) kind = 'date';
            else if (b.querySelector('[role=combobox]')) kind = 'combobox';
            else if (b.querySelector('input[type=checkbox]')) {{ kind = 'multi'; options = [...b.querySelectorAll('input[type=checkbox]')].map(lab); }}
            else if (b.querySelector('input[type=radio]')) {{ kind = 'select';
              options = [...b.querySelectorAll('input[type=radio]')].filter(i => i.name !== 'communicationConsent').map(lab); }}
            out.push({{path: p, label: ((l && l.textContent) || '').replace(/\\s+/g, ' ').trim(), desc: desc.slice(0, 600),
                       kind, options, required: /_required_/.test((l && l.className) || '')}});
          }}
          return JSON.stringify(out); }})()"""))
        out = []
        for d in raw:
            kind, opts = d["kind"], d["options"]
            if kind == "combobox":
                opts, kind = await self._combo_all_options(d["path"]), "select"
            gtype = {"boolean": "multi_value_single_select", "select": "multi_value_single_select",
                     "multi": "multi_value_multi_select", "textarea": "textarea", "file": "input_file"}.get(kind, "input_text")
            label = d["label"] or d["desc"][:300]
            eeo = d["path"].startswith("_systemfield_eeoc") or re.search(
                r"\bgender\b|\brace\b|ethnic|ethincit|hispanic|latin|veteran|disabilit|transgender|sexual|orientation|lgbtq", label, re.I)
            out.append(g.Field(name=d["path"], label=label, type=gtype, required=bool(d["required"]), options=opts,
                               section="eeo" if eeo else "question", description=d["desc"] if d["label"] else "",
                               kind=kind if kind != "unknown" else "unknown"))
        return out

    async def read_fields(self, fields, files):
        """ACTUAL state of every field, read from its container: pressed Yes/No button, checked
        radio/checkbox labels, combobox/date/text values, the attached file's name."""
        return json.loads(await self._js(f"""(() => {{ const out = {{}}; const files = {json.dumps(files or {})};
          const lab = i => {{ const x = document.querySelector('label[for="' + CSS.escape(i.id) + '"]');
                              return x ? x.textContent.replace(/\\s+/g, ' ').trim() : ''; }};
          for (const p of {json.dumps([x.name for x in fields])}) {{
            const b = document.querySelector('[data-field-path="' + CSS.escape(p) + '"]');
            if (!b) {{ out[p] = null; continue; }}
            const e = document.getElementById(p);
            if (p in files) {{
              const fi = b.querySelector('input[type=file]');
              out[p] = (fi && fi.files && fi.files[0]) ? fi.files[0].name : ((b.innerText || '').includes(files[p]) ? files[p] : '');
              continue;
            }}
            if (b.querySelector('button[data-option]')) {{
              const on = b.querySelector('button[data-option][aria-pressed="true"]'); out[p] = on ? on.textContent.trim() : ''; continue; }}
            if (e && (e.tagName === 'TEXTAREA' || (e.tagName === 'INPUT' && !['radio', 'checkbox', 'file'].includes(e.type)))) {{
              out[p] = e.value || ''; continue; }}
            const dp = b.querySelector('.react-datepicker__input-container input'); if (dp) {{ out[p] = dp.value || ''; continue; }}
            const cb = b.querySelector('[role=combobox]'); if (cb) {{ out[p] = cb.value || ''; continue; }}
            const cs = [...b.querySelectorAll('input[type=checkbox]')];
            if (cs.length) {{ out[p] = cs.filter(i => i.checked).map(lab); continue; }}
            const rs = [...b.querySelectorAll('input[type=radio]')].filter(i => i.name !== 'communicationConsent');
            if (rs.length) {{ const c = rs.find(i => i.checked); out[p] = c ? lab(c) : ''; continue; }}
            out[p] = null;
          }}
          return JSON.stringify(out); }})()"""))


class LeverFiller(GreenhouseFiller):
    """Lever (jobs.lever.co/<co>/<id>/apply). A real server-rendered <form>: every control is addressed by
    its `name` (name, email, cards[<id>][field0], eeo[gender], ...), most have no id. Radios/checkboxes are
    wrapped in their <label>; EEO and 'dropdown' cards are NATIVE <select>s — never clicked, because on
    macOS a native select opens an OS menu that runs its own event loop and stalls page automation; they
    are set by value with real change events instead. Résumé upload is async (resumeStorageId fills in
    when it lands). hCaptcha guards Submit: a visible challenge stops the run — it is never solved."""
    READY_JS = "!!document.querySelector('#application-form [name=email]')"

    @staticmethod
    def _el(name):
        # "consent[store]" is a hidden input (value 0) FOLLOWED by the real checkbox of the same
        # name; the first match was the hidden one ("not visible") and the required box stayed empty. A visible
        # control of that name comes first.
        return f"""(n => {{ const all = [...document.querySelectorAll('#application-form [name="' + CSS.escape(n) + '"]')];
            return all.find(e => e.type !== 'hidden') || all[0] || null; }})({json.dumps(name)})"""

    def form_url(self, meta, url):
        return f"https://jobs.lever.co/{meta['token']}/{meta['job_id']}/apply"

    async def present_in_order(self, names):
        return json.loads(await self._js(f"""JSON.stringify({json.dumps(names)}
            .map(n => [n, [...document.querySelectorAll('#application-form [name="' + CSS.escape(n) + '"]')].find(e => e.type !== 'hidden')
                          || document.querySelector('#application-form [name="' + CSS.escape(n) + '"]')])
            .map(p => [p[0], p[1] && (p[1].closest('li') || p[1])])
            .filter(p => p[1] && p[1].getClientRects().length)
            .sort((a, b) => a[1].compareDocumentPosition(b[1]) & 2 ? 1 : -1).map(p => p[0]))"""))

    async def fill_field(self, fld, a):
        kind = await self._js(f"""(() => {{ const e = {self._el(fld.name)}; if (!e) return null;
            return e.tagName === 'SELECT' ? 'select' : e.tagName === 'TEXTAREA' ? 'textarea'
                 : ['file', 'radio', 'checkbox'].includes(e.type) ? e.type : 'text'; }})()""")
        v = a.value
        if kind == "file":
            await self.upload_lever(fld.name, v)
        elif kind in ("radio", "checkbox"):
            await self.fill_values(fld.name, v if isinstance(v, list) else [v])
        elif kind == "select":
            await self.fill_native_select(fld.name, v[0] if isinstance(v, list) else v)
        elif fld.name == "location" or fld.kind == "location":
            a.value = await self.fill_location(fld.name, str(v))
        elif kind in ("text", "textarea"):
            if kind == "textarea":
                await self._sleep(self.pacer.compose(len(str(v))))
            await self.fill_text_expr(self._el(fld.name), v, fld.name)
        else:
            raise FillError(f"{fld.name}: control not found")

    async def upload_lever(self, name, path):
        path = os.path.abspath(path)
        if not os.path.exists(path):
            raise FillError(f"file missing: {path}")
        await self._sleep(self.pacer.upload())
        r = await self._send("Runtime.evaluate", {"expression": self._el(name), "returnByValue": False})
        oid = r.get("result", {}).get("objectId")
        if not oid:
            raise FillError(f"file input {name} not found")
        await self._send("DOM.setFileInputFiles", {"files": [path], "objectId": oid})
        for _ in range(40):              # async: the label reads "Analyzing resume..." then "Success!" (~4.5s)
            await self._sleep(0.5)
            st = await self._js("""(() => { const l = document.querySelector('#application-form .resume-upload-label');
                const t = l ? l.textContent.trim() : '';
                // "Couldn't auto-read resume." = attached, just not parsed for autofill — still uploaded
                return /success|couldn.?t auto-?read/i.test(t) ? 'ok'
                     : (/analy[sz]ing|uploading|^$/i.test(t) ? 'pending' : 'failed: ' + t.slice(0, 60)); })()""")
            if st != "pending":
                break
        if st != "ok":
            raise FillError(f"résumé upload did not complete ({st})")
        self.log.append((name, "upload", os.path.basename(path)))
        # Lever then PARSES the résumé and autofills name/email/phone/company/links a few seconds later.
        # Typing while that lands interleaves both writers ("Kumar GouAlex Raoham Rao" on all
        # three test forms). Wait until the autofill has landed and the values have held for 2s.
        snap = """JSON.stringify([...document.querySelectorAll('#application-form input')]
                    .filter(i => ['text', 'email', 'tel', ''].includes(i.type)).map(i => i.value))"""
        prev, stable, landed, waited = None, 0, False, 0.0
        while waited < 15.0:
            await self._sleep(0.5); waited += 0.5
            vals = json.loads(await self._js(snap))
            landed = landed or any(vals)
            stable = stable + 1 if vals == prev else 0
            prev = vals
            if landed and stable >= 4:
                break
        self.log.append((name, "autofill", f"résumé autofill {'settled' if landed else 'did not appear'} after {waited:.1f}s"))

    def _value_label_js(self, name, value):
        want = re.sub(r"\s+", " ", str(value)).strip()
        return f"""(() => {{ const want = {json.dumps(want)};
            for (const i of document.querySelectorAll('#application-form [name="' + CSS.escape({json.dumps(name)}) + '"]')) {{
              if (i.type === 'hidden') continue;          // Lever's "unchecked" placeholder shares the box's name
              const l = i.closest('label');
              const txt = l ? l.textContent.replace(/\\s+/g, ' ').trim() : '';
              // a label holding a link (a consent's "Privacy Policy"): the box itself is clicked, never the link
              if (i.value === want || txt === want) return (l && !l.querySelector('a[href]')) ? l : i;
            }}
            return null; }})()"""

    async def fill_values(self, name, values):
        for val in values:
            expr = self._value_label_js(name, val)
            state = await self._js(f"(() => {{ const l = {expr}; const i = l && (l.tagName === 'INPUT' ? l : l.querySelector('input[type=checkbox], input[type=radio]')); "
                                   f"return i ? i.checked : null; }})()")
            if state is None:
                raise FillError(f"{name}: no option exactly {str(val)[:60]!r}")
            if state:
                continue
            await self._sleep(self.pacer.think())
            await self._click_node(expr, f"{name} = {str(val)[:30]!r}")
            self.log.append((name, "tick", str(val)[:60]))

    async def fill_native_select(self, name, label):
        want = re.sub(r"\s+", " ", str(label)).strip()
        await self._sleep(self.pacer.think())
        r = await self._js(f"""(() => {{ const s = {self._el(name)}; if (!s || s.tagName !== 'SELECT') return null;
            s.scrollIntoView({{block: 'center', behavior: 'instant'}}); const b = s.getBoundingClientRect();
            return {{x: b.left + b.width * (0.3 + Math.random() * 0.4), y: b.top + b.height / 2}}; }})()""")
        if not r:
            raise FillError(f"{name}: select not found")
        await self._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": r["x"], "y": r["y"]})   # hover, no click
        await self._sleep(random.uniform(0.3, 0.7))
        ok = await self._js(f"""(() => {{ const s = {self._el(name)};
            const o = [...s.options].find(o => o.text.replace(/\\s+/g, ' ').trim() === {json.dumps(want)} && o.value);
            if (!o) return false;
            s.focus(); s.value = o.value;
            s.dispatchEvent(new Event('input', {{bubbles: true}})); s.dispatchEvent(new Event('change', {{bubbles: true}}));
            s.blur(); return s.options[s.selectedIndex].text.replace(/\\s+/g, ' ').trim() === {json.dumps(want)}; }})()""")
        if not ok:
            raise FillError(f"{name}: option {want!r} not in the list")
        self.log.append((name, "select", want))

    async def fill_location(self, name, target):
        """Lever's location autocomplete: type the city, click the suggestion that is EXACTLY `target` —
        or the same city + state with India as its ISO code ('Hyderabad, Telangana, IND'), which is how
        Lever labels it. Returns the label chosen (the read-back compares against that)."""
        try:
            return await self._fill_location(name, target)
        except Exception:
            try:
                await self._key("Escape", "Escape", 27)
                await self._js(f"({self._el(name)}).blur()")   # an open list would cover the next field
            except Exception:
                pass
            raise

    async def _fill_location(self, name, target):
        cands = [target]
        m = re.match(r"^(.*),\s*india$", target, re.I)
        if m:
            cands += [f"{m.group(1)}, IND", f"{m.group(1)}, IN"]
        inp = self._el(name)
        await self._sleep(self.pacer.think())
        await self._click_node(inp, "location")
        if not await self._js(f"document.activeElement === {inp}"):
            raise FillError("location: did not take focus")
        if await self._js(f"({inp}.value || '').length > 0"):
            await self._clear_focused()
        await self._type(target.split(",")[0].strip())
        opt = lambda w: f"""(() => {{ const w = {json.dumps(w)};
            return [...document.querySelectorAll('#application-form .dropdown-results > *')]
              .find(e => e.getClientRects().length && e.textContent.replace(/\\s+/g, ' ').trim() === w) || null; }})()"""
        opts = []
        for i in range(40):
            await self._sleep(0.4)
            opts = json.loads(await self._js("""JSON.stringify([...document.querySelectorAll('#application-form .dropdown-results > *')]
                .filter(e => e.getClientRects().length).map(e => e.textContent.replace(/\\s+/g, ' ').trim()))"""))
            if i == 19 and not opts:
                # 3 of 49 Lever forms (Falconpeak x2, Bluepeak) never showed a suggestion list; a person
                # clears the box and types the city again
                await self._clear_focused()
                await self._sleep(random.uniform(1.0, 2.0))
                await self._type(target.split(",")[0].strip())
                continue
            hit = next((c for c in cands if c in opts), None)
            if hit:
                await self._sleep(random.uniform(0.3, 0.8))
                # any_element: Lever's suggestions are bare <div>s; `opt` selects exactly one by its full text
                await self._click_node(opt(hit), f"location option {hit!r}", block="nearest", any_element=True)
                await self._sleep(0.5)
                self.log.append((name, "location", hit))
                return hit
        raise FillError(f"location: none of {cands} among suggestions {opts[:5]} — refusing to guess")

    async def discover_fields(self, known):
        return []          # Lever renders every card server-side: nothing appears conditionally

    async def read_fields(self, fields, files):
        return json.loads(await self._js(f"""(() => {{ const out = {{}}; const files = {json.dumps(files or {})};
          for (const n of {json.dumps([x.name for x in fields])}) {{
            const els = [...document.querySelectorAll('#application-form [name="' + CSS.escape(n) + '"]')];
            if (!els.length) {{ out[n] = null; continue; }}
            const e = els.find(i => i.type !== 'hidden') || els[0];     // not Lever's hidden "unchecked" placeholder
            // a HIDDEN question (Lever shows its diversity survey only for some locations) is not on the page
            if (!(e.closest('li') || e).getClientRects().length && e.type !== 'file') {{ out[n] = null; continue; }}
            if (n in files) {{
              const l = document.querySelector('#application-form .resume-upload-label');
              out[n] = (e.files && e.files[0] && l && /success|couldn.?t auto-?read/i.test(l.textContent)) ? e.files[0].name : ''; continue; }}
            if (e.type === 'radio') {{ const c = els.find(i => i.checked); out[n] = c ? c.value : ''; continue; }}
            if (e.type === 'checkbox') {{ out[n] = els.filter(i => i.checked).map(i => i.value); continue; }}
            if (e.tagName === 'SELECT') {{ out[n] = e.value ? e.options[e.selectedIndex].text.replace(/\\s+/g, ' ').trim() : ''; continue; }}
            out[n] = e.value || '';
          }}
          return JSON.stringify(out); }})()"""))


def _date_fmt(placeholder):
    """strftime format of a typed date field, read from its placeholder ('DD/MM/YYYY', 'MM-DD-YYYY', 'YYYY-MM-DD');
    None when the placeholder does not say."""
    m = re.fullmatch(r"\s*(DD|MM|YYYY)([/.\- ])(DD|MM|YYYY)\2(DD|MM|YYYY)\s*", (placeholder or "").upper())
    if not m or sorted((m.group(1), m.group(3), m.group(4))) != ["DD", "MM", "YYYY"]:
        return None
    code = {"DD": "%d", "MM": "%m", "YYYY": "%Y"}
    return m.group(2).join(code[x] for x in (m.group(1), m.group(3), m.group(4)))


def _date_iso(value, placeholder):
    """A date field's text as YYYY-MM-DD (read back in the field's own format), else the text unchanged."""
    from datetime import datetime as _dt
    fmt = _date_fmt(placeholder)
    try:
        return _dt.strptime(str(value).strip(), fmt).strftime("%Y-%m-%d") if fmt and value else value
    except ValueError:
        return value


class WorkableFiller(GreenhouseFiller):
    """Workable (apply.workable.com/<acct>/j/<shortcode>/apply/). A React form keyed by the API's field ids:
    text inputs / textareas carry id = field id (the phone is #input_phone, an intl-tel-input whose country the
    page preselects from the visitor's IP); a dropdown is a READONLY combobox #input_<id>_input that owns its
    listbox (aria-controls); a yes/no question is fieldset[data-ui=<id>] of div[role=radio] tiles labelled
    YES / NO over hidden radios valued true / false (checkbox lists the same with role=checkbox); the résumé is
    input[type=file][data-ui=resume]. The page pre-fills Address from the IP — it is always overwritten."""
    READY_JS = "!!document.querySelector('[data-ui=\"apply-button\"]') && !!document.getElementById('email')"

    def form_url(self, meta, url):
        return f"https://apply.workable.com/{meta['token']}/j/{meta['job_id']}/apply/"

    async def open(self, url):
        await super().open(url)
        await self._decline_cookies()

    async def _decline_cookies(self):
        """Privacy-preserving choice on the consent banner, when one is shown. A click on it must not count
        as a stray submit — the guard's counter is restored if the banner's own form tripped it."""
        expr = """[...document.querySelectorAll('button')].find(b => b.getClientRects().length
                    && /^(decline( all)?|reject( all)?|only (necessary|essential)( cookies)?|(strictly )?(necessary|essential)( cookies)? only)$/i
                        .test((b.textContent || '').trim())
                    && (/cookie/i.test(b.getAttribute('data-ui') || '')
                        || !!b.closest('[data-ui*=cookie],[class*=cookie],[id*=cookie],[aria-label*=ookie],[aria-label*=onsent]')))"""
        if not await self._js(f"!!({expr})"):
            return
        before = await self._js("window.__fillOnlySubmits || 0")
        await self._click_node(expr, "cookie banner: decline")
        await self._sleep(random.uniform(0.6, 1.0))
        if (await self._js("window.__fillOnlySubmits || 0")) != before:
            await self._js(f"window.__fillOnlySubmits = {int(before)}")
        self.log.append(("<cookies>", "decline", "non-essential cookies declined"))

    # JS builders: `n` is a JS EXPRESSION naming the field (a quoted literal, or a loop variable)
    @staticmethod
    def _node_js(n):
        """the element that stands for field `n` on the page (its position orders the fill)"""
        return (f"""(document.getElementById({n} === 'phone' ? 'input_phone' : {n})
                    || document.getElementById('input_' + {n} + '_input')
                    || document.querySelector('fieldset[data-ui="' + CSS.escape({n}) + '"]')
                    || document.querySelector('input[type=file][data-ui="' + CSS.escape({n}) + '"]')
                    || document.querySelector('[data-ui="' + CSS.escape({n}) + '"]'))""")

    @staticmethod
    def _input_js(n):
        """the visible text control of field `n`: by id, else by name (never the hidden mirror inputs)"""
        return (f"""(document.getElementById({n})
                    || document.querySelector('input[name="' + CSS.escape({n}) + '"]:not([type=hidden]):not([aria-hidden=true]),'
                                              + 'textarea[name="' + CSS.escape({n}) + '"]'))""")

    @staticmethod
    def _file_js(n):
        return (f"""(document.querySelector('input[type=file][data-ui="' + CSS.escape({n}) + '"]')
                    || document.querySelector('[data-ui="' + CSS.escape({n}) + '"] input[type=file]'))""")

    # an option tile's own text: the LAST id in its aria-labelledby is the option label ("YES", or a radio list's
    # "Yes – 3+ years of experience", which sits beside the tile, not inside it); the first id is the question
    _OPT_TEXT = """(t => { const ids = (t.getAttribute('aria-labelledby') || '').split(/\\s+/).filter(Boolean);
                           const own = ids.length > 1 ? document.getElementById(ids[ids.length - 1]) : null;
                           return ((own || t).textContent || '').replace(/\\s+/g, ' ').trim(); })"""

    # the field's own block (label + control): the nearest ancestor of the input that holds a *_label element
    _HOLDER = """(i => { for (let x = i && i.parentElement, k = 0; x && k < 9; x = x.parentElement, k++)
                           if (x.querySelector('[id$="_label"]')) return x; return null; })"""

    async def present_in_order(self, names):
        return json.loads(await self._js(f"""JSON.stringify({json.dumps(names)}
            .map(n => [n, {self._node_js('n')}])
            .filter(p => p[1] && (p[1].getClientRects().length || p[1].type === 'file'))
            .sort((a, b) => a[1].compareDocumentPosition(b[1]) & 2 ? 1 : -1).map(p => p[0]))"""))

    async def fill_field(self, fld, a):
        v = a.value
        if fld.kind == "file":
            await self.upload_workable(fld.name, v)
        elif fld.kind == "boolean":
            want = str(v[0] if isinstance(v, list) else v).strip().lower()
            if want not in ("yes", "no"):
                raise FillError(f"{fld.name}: a yes/no question got {str(v)[:40]!r}")
            await self.fill_tiles(fld.name, [want])
        elif fld.kind == "multi":
            await self.fill_tiles(fld.name, v if isinstance(v, list) else [v])
        elif fld.kind == "radio":
            await self.fill_tiles(fld.name, [v[0] if isinstance(v, list) else v])
        elif fld.kind == "select":
            await self.fill_select(f"input_{fld.name}_input", v[0] if isinstance(v, list) else v)
        elif fld.kind == "phone" or fld.name == "phone":
            await self.fill_phone(fld.name, v)
        elif fld.kind == "date":
            await self.fill_date(fld.name, v[0] if isinstance(v, list) else v)
        elif fld.kind in ("text", "email", "textarea", "number"):
            if fld.kind == "textarea":
                await self._sleep(self.pacer.compose(len(str(v))))
            # custom questions' inputs have NO id (Greenstack's number fields: name + data-ui only)
            await self.fill_text_expr(self._input_js(json.dumps(fld.name)), v, fld.name)
            if fld.name == "address":     # an address autocomplete may have opened over the next field
                await self._key("Escape", "Escape", 27)
        else:
            raise FillError(f"{fld.name}: Workable field kind {fld.kind!r} is not supported by the filler")

    async def fill_phone(self, name, value):
        """Type the NATIONAL number when the picker already shows the number's own country code (+91), so the
        code is not entered twice; anything else is typed in full international form."""
        el = "input_phone" if name == "phone" else name
        dial = (await self._js("(document.querySelector('.iti__selected-dial-code') || {}).textContent || ''") or "").strip()
        num = str(value).strip()
        m = re.match(r"^\+(\d{1,3})[\s-]*(.+)$", num)
        if m and dial == "+" + m.group(1):
            num = m.group(2)
        await self.fill_text(el, num)

    async def fill_date(self, name, iso):
        """A date question is a react-datepicker over a TEXT input whose placeholder gives the format (DD/MM/YYYY on
        Workable, e.g. Oakfield' "When will you be available to start?", held on /13 for want of
        this). Typed in that format, then proven twice: the day the calendar marks selected, and the text read
        back as the same YYYY-MM-DD. The calendar it opened is closed again."""
        from datetime import datetime as _dt
        iso = str(iso).strip()[:10]
        try:
            d = _dt.strptime(iso, "%Y-%m-%d")
        except ValueError:
            raise FillError(f"{name}: date {iso!r} is not YYYY-MM-DD")
        el = self._input_js(json.dumps(name))
        ph = await self._js(f"(() => {{ const e = {el}; return e ? (e.placeholder || '') : null; }})()")
        if ph is None:
            raise FillError(f"{name}: date input not found")
        fmt = _date_fmt(ph)
        if not fmt:
            raise FillError(f"{name}: date format unknown (placeholder {ph!r})")
        typed = d.strftime(fmt)
        await self.fill_text_expr(el, typed, name)
        await self._sleep(random.uniform(0.4, 0.8))
        sel = await self._js("(() => { const s = document.querySelector('.react-datepicker__day--selected');"
                             " return s ? s.getAttribute('aria-label') : null; })()")
        await self._key("Escape", "Escape", 27)
        if sel and not (d.strftime("%B") in sel and str(d.year) in sel and re.search(rf"\b{d.day}(st|nd|rd|th)?\b", sel)):
            raise FillError(f"{name}: the calendar took another day ({sel!r}) for {typed}")
        got = _date_iso(await self._js(f"(({el}) || {{}}).value || ''"), ph)
        if got != iso:
            raise FillError(f"{name}: date reads back {got!r}, meant {iso}")
        self.log.append((name, "date", typed))

    def _tile_js(self, name, want):
        want = re.sub(r"\s+", " ", str(want)).strip().lower()
        return f"""(() => {{ const want = {json.dumps(want)};
            const k = CSS.escape({json.dumps(name)});      // yes/no + radio lists: <fieldset>; checkbox lists: div[role=group]
            const fs = document.querySelector('fieldset[data-ui="' + k + '"],[role=group][data-ui="' + k + '"],[role=radiogroup][data-ui="' + k + '"]');
            if (!fs) {{                     // a lone consent box (onlyTrueAllowed): div[data-ui=<id>] holding one checkbox
              const lone = [...document.querySelectorAll('div[data-ui="' + k + '"] [role=checkbox]')];
              return (lone.length === 1 && want === 'yes') ? lone[0] : null;
            }}
            return [...fs.querySelectorAll('[role=radio],[role=checkbox]')]
              .find(t => {self._OPT_TEXT}(t).toLowerCase() === want) || null; }})()"""

    async def fill_tiles(self, name, labels):
        for lab in labels:
            expr = self._tile_js(name, lab)
            state = await self._js(f"(() => {{ const t = {expr}; return t ? t.getAttribute('aria-checked') : null; }})()")
            if state is None:
                raise FillError(f"{name}: no option exactly {str(lab)[:60]!r}")
            if state == "true":
                continue
            await self._sleep(self.pacer.think())
            await self._click_node(expr, f"{name} = {str(lab)[:30]!r}")
            await self._sleep(random.uniform(0.2, 0.4))
            if await self._js(f"(() => {{ const t = {expr}; return t ? t.getAttribute('aria-checked') : null; }})()") != "true":
                raise FillError(f"{name}: {str(lab)[:30]!r} did not take after the click")
            self.log.append((name, "tick", str(lab)[:60]))

    async def upload_workable(self, name, path):
        path = os.path.abspath(path)
        if not os.path.exists(path):
            raise FillError(f"file missing: {path}")
        await self._sleep(self.pacer.upload())
        r = await self._send("Runtime.evaluate", {"expression": self._file_js(json.dumps(name)), "returnByValue": False})
        oid = r.get("result", {}).get("objectId")
        if not oid:
            raise FillError(f"file input {name} not found")
        await self._send("DOM.setFileInputFiles", {"files": [path], "objectId": oid})
        base = os.path.basename(path)
        st = "pending"
        for _ in range(40):          # the file goes to storage first; the field then shows its name
            await self._sleep(0.5)
            st = await self._js(f"""(() => {{ const i = {self._file_js(json.dumps(name))};
                const box = {self._HOLDER}(i); const t = box ? box.textContent || '' : '';
                if (t.includes({json.dumps(base)})) return /uploading|\\d+\\s*%/i.test(t) ? 'pending' : 'ok';
                if (/fail|error|too large|not supported|try again/i.test(t)) return 'failed: ' + t.trim().slice(0, 80);
                return 'pending'; }})()""")
            if st != "pending":
                break
        if st != "ok":
            raise FillError(f"{name}: upload did not complete ({st})")
        self.log.append((name, "upload", base))

    async def discover_fields(self, known):
        return []          # every Workable field comes from the form API; nothing is DOM-only

    async def read_fields(self, fields, files):
        kinds = {x.name: x.kind for x in fields}
        out = json.loads(await self._js(f"""(() => {{ const out = {{}}; const files = {json.dumps(files or {})};
          const kinds = {json.dumps(kinds)}; const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
          for (const n of Object.keys(kinds)) {{
            const k = kinds[n];
            if (n in files) {{
              const i = {self._file_js('n')}; const box = {self._HOLDER}(i);
              out[n] = box && (box.textContent || '').includes(files[n]) ? files[n] : '';
              continue;
            }}
            const q = CSS.escape(n);
            const fs = document.querySelector('fieldset[data-ui="' + q + '"],[role=group][data-ui="' + q + '"],[role=radiogroup][data-ui="' + q + '"]');
            const lone = !fs && k === 'boolean' && [...document.querySelectorAll('div[data-ui="' + q + '"] [role=checkbox]')];
            if (lone && lone.length === 1) {{          // a required "I accept the privacy notice" box
              out[n] = lone[0].getAttribute('aria-checked') === 'true' ? 'Yes' : ''; continue;
            }}
            if (fs && (k === 'boolean' || k === 'multi' || k === 'radio')) {{
              const on = [...fs.querySelectorAll('[role=radio],[role=checkbox]')].filter(t => t.getAttribute('aria-checked') === 'true')
                           .map(t => {self._OPT_TEXT}(t));
              out[n] = k === 'boolean' ? (on[0] ? on[0][0].toUpperCase() + on[0].slice(1).toLowerCase() : '')
                     : k === 'radio' ? (on[0] || '') : on;
              continue;
            }}
            if (k === 'select') {{
              const c = document.getElementById('input_' + n + '_input');
              out[n] = c ? norm(c.value) : null; continue;
            }}
            if (k === 'date') {{                       // [text, placeholder]: made YYYY-MM-DD below
              const e = {self._input_js('n')};
              out[n] = e ? [e.value || '', e.placeholder || ''] : null; continue;
            }}
            if (n === 'phone' || k === 'phone') {{
              const p = document.getElementById(n === 'phone' ? 'input_phone' : n);
              if (!p) {{ out[n] = null; continue; }}
              const dial = norm((document.querySelector('.iti__selected-dial-code') || {{}}).textContent);
              const v = norm(p.value);
              out[n] = v && !v.startsWith('+') && dial ? dial + ' ' + v : v; continue;
            }}
            const e = {self._input_js('n')};
            out[n] = e ? (e.value || '') : null;
          }}
          return JSON.stringify(out); }})()"""))
        for n, v in out.items():
            if kinds.get(n) == "date" and isinstance(v, list):
                out[n] = _date_iso(v[0], v[1])
        return out


class NativeFormFiller(GreenhouseFiller):
    """Forms built from plain HTML controls addressed by `name` (Recruitee, BambooHR): text inputs and
    textareas typed like a person; radios / checkboxes clicked through their own <label> and matched by the
    label's text; native <select>s set by option text with real change events (never clicked open: a native
    menu stalls page automation on macOS); a date input set through the native value setter."""

    # JS: the control that stands for field `n` (an expression naming the field); subclasses map special names
    def _el_js(self, n):
        return (f"""[...document.querySelectorAll('[name="' + CSS.escape({n}) + '"]')]
                    .find(e => e.type !== 'hidden' && (e.getClientRects().length || e.type === 'file'
                               || e.tagName === 'SELECT' || e.type === 'radio' || e.type === 'checkbox')) || null""")

    def _el(self, name):
        return f"({self._el_js(json.dumps(name))})"

    # an option input's own text: its <label for>, the <label> around it, else its value
    _OPT = """(i => ((i.labels && i.labels[0]) || i.closest('label') || {textContent: i.value}).textContent
                    .replace(/\\s+/g, ' ').trim())"""
    _VIS = """(i => { const l = (i.labels && i.labels[0]) || i.closest('label');
                      return (l && l.getClientRects().length) ? l : i; })"""

    def _option_js(self, name, label):
        want = re.sub(r"\s+", " ", str(label)).strip().lower()
        return f"""(() => {{ const want = {json.dumps(want)};
            const opts = [...document.querySelectorAll('input[name="' + CSS.escape({json.dumps(name)}) + '"]')]
                           .filter(i => i.type === 'radio' || i.type === 'checkbox');
            const i = opts.find(i => {self._OPT}(i).toLowerCase() === want)
                   || opts.find(i => (i.value || '').replace(/\\s+/g, ' ').trim().toLowerCase() === want);
            return i ? {self._VIS}(i) : null; }})()"""

    def _input_of_js(self, name, label):
        """the <input> behind the option the click target stands for"""
        return f"""(t => !t ? null : t.tagName === 'INPUT' ? t : (t.control || t.querySelector('input')))({self._option_js(name, label)})"""

    async def present_in_order(self, names):
        return json.loads(await self._js(f"""JSON.stringify({json.dumps(names)}
            .map(n => [n, {self._el_js('n')}])
            .filter(p => p[1])
            .sort((a, b) => a[1].compareDocumentPosition(b[1]) & 2 ? 1 : -1).map(p => p[0]))"""))

    # SAFETY: a honeypot is a trap for bots — filling one silently marks the application as spam. Fields come
    # only from the platform's schema, but if a schema ever named one (or a name collided), refuse to touch it:
    # hp_* / nickname_* names, a "leave this field blank" label, or a TEXT control hidden off-screen / aria-hidden.
    # Only text entry gets the hidden test: file inputs, radios / checkboxes and native <select>s behind custom
    # widgets (BambooHR's State / Country) are hidden by design.
    _HONEYPOT = """(e => { if (!e) return false;
        const lab = ((e.labels && e.labels[0]) || {}).textContent || '';
        if (/^(hp_|nickname_)|honeypot/i.test(e.name || e.id || '') || /leave (this|it) (field )?(blank|empty)/i.test(lab)) return true;
        if (!(e.tagName === 'TEXTAREA' || (e.tagName === 'INPUT' && /^(text|email|tel|url|number|search|)$/.test(e.type)))) return false;
        const r = e.getBoundingClientRect();
        return !!e.closest('[aria-hidden="true"]') || (r.width > 0 && r.right <= 0); })"""

    async def _refuse_honeypot(self, fld):
        if await self._js(f"{self._HONEYPOT}({self._el(fld.name)})"):
            raise FillError(f"{fld.name}: looks like a honeypot (hidden trap field) — never filled")

    async def fill_field(self, fld, a):
        v = a.value
        one = v[0] if isinstance(v, list) else v
        await self._refuse_honeypot(fld)
        if fld.kind == "file":
            await self.upload_expr(self._el(fld.name), v, fld.name)
        elif fld.kind == "boolean":
            want = str(one).strip().lower()
            if want not in ("yes", "no"):
                raise FillError(f"{fld.name}: a yes/no question got {str(v)[:40]!r}")
            await self.fill_options(fld.name, [want.capitalize()], single=True)
        elif fld.kind == "radio":
            await self.fill_options(fld.name, [one], single=True)
        elif fld.kind == "multi":
            await self.fill_options(fld.name, v if isinstance(v, list) else [v], single=False)
        elif fld.kind == "select":
            await self.fill_native_select_expr(self._el(fld.name), one, fld.name)
        elif fld.kind == "date":
            await self.fill_date_input(fld.name, str(one))
        elif fld.kind == "phone":
            await self.fill_phone_input(fld.name, str(one))
        elif fld.kind in ("text", "email", "url", "number", "textarea"):
            if await self._js(f"(e => !!e && e.tagName === 'SELECT')({self._el(fld.name)})"):
                return await self.fill_native_select_expr(self._el(fld.name), one, fld.name)   # options load late
            if await self._js(f"(e => !!e && e.classList.contains('pac-target-input'))({self._el(fld.name)})"):
                return await self.fill_places(fld.name, str(one))
            if fld.kind == "textarea":
                await self._sleep(self.pacer.compose(len(str(v))))
            await self.fill_text_expr(self._el(fld.name), v, fld.name)
        else:
            raise FillError(f"{fld.name}: field kind {fld.kind!r} is not supported by the filler")

    async def fill_places(self, name, target):
        """A Google Places box (class pac-target-input; RippleHire's Current Location): typed text alone is dropped
        unless a suggestion is PICKED. Type the city, then click the suggestion reading EXACTLY `target`
        ('Hyderabad, Telangana, India') — never the first one (two of Hyderabad's are in Pakistan)."""
        inp = self._el(name)
        await self._sleep(self.pacer.think())
        await self._click_node(inp, name)
        if not await self._js(f"document.activeElement === {inp}"):
            raise FillError(f"{name}: did not take focus")
        if await self._js(f"({inp}.value || '').length > 0"):
            await self._clear_focused()
        await self._type(target.split(",")[0].strip())
        items = """[...document.querySelectorAll('.pac-container .pac-item')].filter(e => e.getClientRects().length)"""
        full = """(e => [e.querySelector('.pac-item-query'), ...[...e.children].filter(c => c.tagName === 'SPAN' &&
                       !c.classList.contains('pac-item-query') && !c.classList.contains('pac-icon'))]
                    .map(c => c ? c.textContent.replace(/\\s+/g, ' ').trim() : '').filter(Boolean).join(', '))"""
        want = re.sub(r"\s+", " ", target).strip()
        opts = []
        for _ in range(20):
            await self._sleep(0.4)
            opts = json.loads(await self._js(f"JSON.stringify({items}.map({full}))"))
            if want in opts:
                await self._sleep(random.uniform(0.3, 0.8))          # a person reads the list first
                await self._click_node(f"{items}.find(e => {full}(e) === {json.dumps(want)}) || null",
                                       f"{name} option {want!r}", block="nearest", any_element=True)
                for _ in range(10):
                    await self._sleep(0.3)
                    if (await self._js(f"{inp}.value") or "").strip().lower().startswith(want.split(",")[0].lower()):
                        self.log.append((name, "places", want))
                        return
                raise FillError(f"{name}: picked {want!r} but the box reads {await self._js(f'{inp}.value')!r}")
        await self._key("Escape", "Escape", 27)
        raise FillError(f"{name}: {want!r} not among suggestions {opts[:5]} — refusing to guess")

    async def fill_options(self, name, labels, single):
        for lab in labels:
            inp = self._input_of_js(name, lab)
            state = await self._js(f"(() => {{ const i = {inp}; return i ? i.checked : null; }})()")
            if state is None:
                raise FillError(f"{name}: no option exactly {str(lab)[:60]!r}")
            if state:
                continue
            await self._sleep(self.pacer.think())
            await self._click_node(self._option_js(name, lab), f"{name} = {str(lab)[:30]!r}")
            await self._sleep(random.uniform(0.2, 0.4))
            if not await self._js(f"(() => {{ const i = {inp}; return !!i && i.checked; }})()"):
                raise FillError(f"{name}: {str(lab)[:30]!r} did not take after the click")
            self.log.append((name, "tick", str(lab)[:60]))

    async def fill_native_select_expr(self, expr, label, what):
        want = re.sub(r"\s+", " ", str(label)).strip()
        await self._sleep(self.pacer.think())
        ok = await self._js(f"""(() => {{ const s = {expr}; if (!s || s.tagName !== 'SELECT') return 'missing';
            const o = [...s.options].find(o => o.text.replace(/\\s+/g, ' ').trim().toLowerCase() === {json.dumps(want.lower())} && o.value);
            if (!o) return 'no option';
            Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(s, o.value);
            s.dispatchEvent(new Event('input', {{bubbles: true}})); s.dispatchEvent(new Event('change', {{bubbles: true}}));
            return s.options[s.selectedIndex] && s.options[s.selectedIndex].value === o.value ? 'ok' : 'did not stick'; }})()""")
        if ok != "ok":
            raise FillError(f"{what}: select {want!r}: {ok}")
        await self._sleep(random.uniform(0.3, 0.6))
        self.log.append((what, "select", want))

    async def fill_date_input(self, name, iso):
        """A native <input type=date> takes YYYY-MM-DD through its value setter (typing into one depends on
        the browser locale); a text date field is typed in the format its placeholder shows."""
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso.strip()):
            raise FillError(f"{name}: date {iso!r} is not YYYY-MM-DD")
        el = self._el(name)
        typ = await self._js(f"(() => {{ const e = {el}; return e ? [e.type, e.placeholder || ''] : null; }})()")
        if not typ:
            raise FillError(f"{name}: date input not found")
        y, m, d = iso.strip().split("-")
        if typ[0] == "date":
            await self._click_node(el, name)
            await self._js(f"""(() => {{ const e = {el};
                Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(e, {json.dumps(iso.strip())});
                e.dispatchEvent(new Event('input', {{bubbles: true}})); e.dispatchEvent(new Event('change', {{bubbles: true}}));
                e.blur(); }})()""")
            if await self._js(f"({el}).value") != iso.strip():
                raise FillError(f"{name}: date did not stick")
        else:
            mon = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()[int(m) - 1]
            ph = typ[1].lower()
            text = (f"{d} {mon} {y}" if "mon" in ph else f"{y}-{m}-{d}" if ph.startswith("y")
                    else f"{d}/{m}/{y}" if ph.startswith("d") else f"{m}/{d}/{y}")
            await self.fill_text_expr(el, text, name)
            await self._key("Escape", "Escape", 27)         # close the calendar popup it opened
        self.log.append((name, "date", iso))

    async def fill_phone_input(self, name, value):
        """Type the NATIONAL number when the form's own country picker already shows India (the page picks it
        from the visitor's IP), else the full international number. Verified by digits, not formatting."""
        el = self._el(name)
        num = value.strip()
        picker = await self._js(f"""(() => {{ const e = {el}; if (!e) return '';
            for (let x = e.parentElement, k = 0; x && k < 4; x = x.parentElement, k++) {{
              const b = x.querySelector('button,select,[role=combobox]');
              if (b) return (b.tagName === 'SELECT' ? (b.options[b.selectedIndex] || {{}}).text : (b.textContent || b.getAttribute('aria-label'))) || ''; }}
            return ''; }})()""") or ""
        m = re.match(r"^\+91[\s-]*(.+)$", num)
        maxlen = await self._js(f"(e => e && e.maxLength > 0 ? e.maxLength : 0)({el})")
        if m and (re.search(r"india|\+91|🇮🇳", picker, re.I) or maxlen == 10):
            num = re.sub(r"\D", "", m.group(1)) if maxlen == 10 else m.group(1)   # RippleHire: exactly 10 digits
        await self.fill_text_expr(el, num, name)

    async def _verify_typed(self, expr, text, what):
        # a phone input may re-format the national number as +91 ...: the digits must END with what was typed
        if re.fullmatch(r"[\d\s()+-]{7,}", text or "") and _digits(text):
            got = await self._js(f"({expr}).value")
            if _digits(got).endswith(_digits(text)):
                return
        await super()._verify_typed(expr, text, what)

    async def upload_expr(self, expr, path, what):
        path = os.path.abspath(path)
        if not os.path.exists(path):
            raise FillError(f"file missing: {path}")
        await self._sleep(self.pacer.upload())
        r = await self._send("Runtime.evaluate", {"expression": expr, "returnByValue": False})
        oid = r.get("result", {}).get("objectId")
        if not oid:
            raise FillError(f"file input {what} not found")
        await self._send("DOM.setFileInputFiles", {"files": [path], "objectId": oid})
        base = os.path.basename(path)
        for _ in range(40):           # the page shows the file's name once it has taken it
            await self._sleep(0.5)
            if await self._js(f"(document.body.innerText || '').includes({json.dumps(base)})"):
                self.log.append((what, "upload", base))
                return
        raise FillError(f"{what}: upload did not show {base!r} on the page")

    async def discover_fields(self, known):
        return []          # every field comes from the platform's form API

    async def read_fields(self, fields, files):
        kinds = {x.name: x.kind for x in fields}
        return json.loads(await self._js(f"""(() => {{ const out = {{}}; const files = {json.dumps(files or {})};
          const kinds = {json.dumps(kinds)}; const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
          const page = document.body.innerText || '';
          for (const n of Object.keys(kinds)) {{
            const k = kinds[n];
            if (n in files) {{ out[n] = page.includes(files[n]) ? files[n] : ''; continue; }}
            if (k === 'boolean' || k === 'radio' || k === 'multi') {{
              const on = [...document.querySelectorAll('input[name="' + CSS.escape(n) + '"]')].filter(i => i.checked)
                           .map(i => {self._OPT}(i));
              out[n] = k === 'multi' ? on : (on[0] || ''); continue;
            }}
            const e = {self._el_js('n')};
            if (!e) {{ out[n] = null; continue; }}
            if (e.tagName === 'SELECT') {{ out[n] = e.selectedIndex >= 0 && e.value ? norm(e.options[e.selectedIndex].text) : ''; continue; }}
            let v = e.value || '';
            if (k === 'date' && /^\\d{{2}}\\/\\d{{2}}\\/\\d{{4}}$/.test(v) && /^\\s*d/i.test(e.placeholder || '')) {{
              const p = v.split('/'); v = p[2] + '-' + p[1] + '-' + p[0];          // dd/mm/yyyy -> ISO
            }}
            const dm = k === 'date' && /^(\\d{{1,2}}) ([A-Za-z]{{3}})[a-z]* (\\d{{4}})$/.exec(v.trim());
            if (dm) {{                                                              // 09 Nov 2026 -> ISO
              const mi = 'janfebmaraprmayjunjulaugsepoctnovdec'.indexOf(dm[2].toLowerCase()) / 3 + 1;
              if (mi > 0) v = dm[3] + '-' + String(mi).padStart(2, '0') + '-' + dm[1].padStart(2, '0');
            }}
            out[n] = v;
          }}
          return JSON.stringify(out); }})()"""))


class RecruiteeFiller(NativeFormFiller):
    """Recruitee (<co>.recruitee.com/o/<slug>/c/new, often redirected to the company's own careers domain).
    Controls are named candidate.name / .email / .phone / .cv and candidate.openQuestionAnswers.<id>.content
    (text, date, single choice: radios valued by the option text) / .flag (yes/no: radios true|false labelled
    Yes / No) / .multiContent (checkboxes). The button says "Send"."""
    READY_JS = "!!document.querySelector('input[name=\"candidate.email\"]')"
    SUBMIT_RE = r"^\s*(send|submit)(\s+(my\s+|your\s+)?application)?\s*$"

    def form_url(self, meta, url):
        return f"https://{meta['token']}.recruitee.com/o/{meta['job_id']}/c/new"

    async def fill_phone_input(self, name, value):
        # its phone box reads every number as international: a national "63005..." became "+63 00507972"
        await self.fill_text_expr(self._el(name), value.strip(), name)

    async def open(self, url):
        await super().open(url)
        await WorkableFiller._decline_cookies(self)


class BambooHRFiller(NativeFormFiller):
    """BambooHR (<co>.bamboohr.com/careers/<id>): the form opens behind "Apply for This Job". Standard fields
    are inputs with id == the API key (firstName, email, desiredPay ...) or name '<key>.value' (address
    block); State and Country are hidden native selects behind Fabric buttons — Country is set FIRST, since
    the State list loads for the chosen country. Custom questions are named customQuestionAnswers.<type>_<id>.
    The form carries a honeypot ("Please leave this field blank") that is never touched: only API fields are."""
    READY_JS = ("!!document.getElementById('firstName') || [...document.querySelectorAll('a,button')]"
                ".some(b => /apply for this job/i.test(b.textContent || ''))")

    def form_url(self, meta, url):
        return f"https://{meta['token']}.bamboohr.com/careers/{meta['job_id']}"

    async def open(self, url):
        await super().open(url)
        await WorkableFiller._decline_cookies(self)
        # a web-push "slidedown" prompt can sit over the page: dismiss it (declining, never allowing)
        if await self._js("(b => !!b && b.getBoundingClientRect().top >= 0 && b.getBoundingClientRect().height > 0)"
                          "(document.querySelector('button[aria-label=\"Dismiss slidedown\"]'))"):
            await self._click_node("document.querySelector('button[aria-label=\"Dismiss slidedown\"]')", "push prompt: dismiss")
            await self._sleep(random.uniform(0.4, 0.8))
        if not await self._js("!!document.getElementById('firstName')"):
            btn = """[...document.querySelectorAll('a,button')].filter(b => b.getClientRects().length)
                       .find(b => /^\\s*apply for this job\\s*$/i.test(b.textContent || '')) || null"""
            diag = await self._js(f"""(() => {{ const b = {btn}; if (!b) return 'no button';
                b.scrollIntoView({{block: 'center', behavior: 'instant'}}); const r = b.getBoundingClientRect();
                const h = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                return h ? (b.contains(h) ? 'ok' : h.tagName + ' ' + String(h.className).slice(0, 80) + ' | ' + (h.textContent || '').trim().slice(0, 60)) : 'nothing at point'; }})()""")
            if diag != "ok":
                self.log.append(("<apply-button>", "covered", str(diag)[:160]))
            await self._click_node(btn, "Apply for This Job")
            for _ in range(30):
                await self._sleep(0.5)
                if await self._js("!!document.getElementById('firstName')"):
                    break
            else:
                raise FillError("BambooHR form did not open after 'Apply for This Job'")
            for _ in range(20):          # it slides in: wait until First Name has a stable, non-empty box
                a1 = await self._js("JSON.stringify((document.getElementById('firstName') || {getBoundingClientRect: () => ({})}).getBoundingClientRect())")
                await self._sleep(0.3)
                a2 = await self._js("JSON.stringify((document.getElementById('firstName') || {getBoundingClientRect: () => ({})}).getBoundingClientRect())")
                if a1 == a2 and '"height":0' not in a1 and a1 != "{}":
                    break
            await self._sleep(self.pacer.page_read())

    # Country / State are Fabric selects: a hidden <select> holding only the CURRENT option, driven by a toggle
    # button that opens a menu (search box + menuitems). Driven like a person: open, type, click the exact item.
    def _fab_toggle(self, name):
        return f"""(s => {{ if (!s || s.tagName !== 'SELECT') return null;      // only a select's own toggle
              for (let b = s.parentElement, k = 0; b && k < 3; b = b.parentElement, k++) {{
                const t = [...b.querySelectorAll('button[aria-haspopup]')].find(x => x.getClientRects().length);
                if (t) return t; }} return null; }})({self._el(name)})"""

    async def fill_native_select_expr(self, expr, label, what):
        tog = self._fab_toggle(what)
        if not await self._js(f"!!({tog})"):
            return await super().fill_native_select_expr(expr, label, what)
        want = re.sub(r"\s+", " ", str(label)).strip()
        if (await self._js(f"(({tog}).textContent || '').replace(/\\s+/g, ' ').trim()")) == want:
            return
        await self._sleep(self.pacer.think())
        await self._click_node(tog, f"{what} menu")
        await self._sleep(random.uniform(0.4, 0.7))
        if await self._js("!!document.activeElement && document.activeElement.tagName === 'INPUT' && /search/i.test(document.activeElement.placeholder || '')"):
            await self._type(want[:12])
            await self._sleep(random.uniform(0.5, 0.9))
        item = f"""[...document.querySelectorAll('[role=menuitem],[role=option]')].filter(o => o.getClientRects().length)
                     .find(o => (o.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase() === {json.dumps(want.lower())}) || null"""
        if not await self._js(f"!!({item})"):
            await self._key("Escape", "Escape", 27)
            raise FillError(f"{what}: no menu item exactly {want!r}")
        await self._click_node(item, f"{what} = {want!r}", any_element=True)
        await self._sleep(random.uniform(0.4, 0.8))
        got = await self._js(f"(({tog}).textContent || '').replace(/\\s+/g, ' ').trim()")
        if got != want:
            raise FillError(f"{what}: shows {got!r} after choosing {want!r}")
        self.log.append((what, "select", want))

    async def read_fields(self, fields, files):
        out = await super().read_fields(fields, files)
        for x in fields:
            tog = self._fab_toggle(x.name)
            if await self._js(f"!!({tog})"):
                out[x.name] = await self._js(f"(({tog}).textContent || '').replace(/\\s+/g, ' ').trim()")
        return out

    def _el_js(self, n):
        return (f"""(n => {{
            if (n === 'resumeFileId' || n === 'coverLetterFileId') {{
              const want = n === 'resumeFileId' ? /resume|cv/i : /cover/i;
              const fs = [...document.querySelectorAll('input[type=file]')];
              return fs.find(f => {{ for (let x = f.parentElement, k = 0; x && k < 6; x = x.parentElement, k++)
                                       if (want.test(x.textContent || '')) return true; return false; }}) || (n === 'resumeFileId' ? fs[0] : null) || null;
            }}
            if (n === 'dateAvailable') return [...document.querySelectorAll('input')].find(i => i.labels && i.labels[0]
                                                && /^\\s*date available/i.test(i.labels[0].textContent || '')) || null;
            return document.getElementById(n)
                || [...document.querySelectorAll('[name="' + CSS.escape(n) + '"],[name="' + CSS.escape(n + '.value') + '"]')]
                     .find(e => e.type !== 'hidden') || null; }})({n})""")

    async def present_in_order(self, names):
        order = await super().present_in_order(names)
        if "countryId" in order and "state" in order:      # the State list depends on the Country
            order.remove("countryId")
            order.insert(order.index("state"), "countryId")
        return order


class BreezyFiller(NativeFormFiller):
    """Breezy (<co>.breezy.hr/p/<id>-<slug>/apply): an AngularJS 1.2 form of plain named controls — cName, cEmail,
    cPhoneNumber, cResume (hidden file input; the file is uploaded and its name shown), cSummary, cCoverLetter,
    gdprAgreement — plus the questionnaire, rendered client-side as section_<sectionId>_question_<i> (radios
    inside <label>s, checkboxes with a sibling <span> label, native <select>, type=date). The final control is a
    type=button "Submit Application" (ng-click=apply), so only the click guard stands between a stray click
    and a sent application — it matches by text. A successful apply navigates to <apply path>/submitted.
    The off-screen honeypot hp_* is never a Field and the honeypot guard refuses it anyway."""
    # Angular has compiled the form once its ngModel classes are on the inputs (the server HTML has none)
    READY_JS = "!!document.querySelector('[name=\"cEmail\"].ng-pristine, [name=\"cEmail\"].ng-dirty')"
    SUBMIT_RE = r"^\s*submit(\s+(my\s+|your\s+)?application)?\s*$"
    CONFIRM_URL_RE = r"/apply/submitted\b|/submitted/?([?#]|$)"
    # checkbox questions have no <label>: the option text is the <span> right after the input. A consent box whose
    # <label> holds a whole privacy notice (ccpaAgreement, ) is read by its first paragraph only.
    _OPT = """(i => (l => (l.querySelector && l.querySelector('p') || l).textContent.replace(/\\s+/g, ' ').trim())(
                     (i.labels && i.labels[0]) || i.closest('label')
                     || (i.nextElementSibling && i.nextElementSibling.tagName === 'SPAN' ? i.nextElementSibling : null)
                     || {textContent: i.value}))"""

    def form_url(self, meta, url):
        return f"https://{meta['token']}.breezy.hr/p/{meta['job_id']}/apply"

    async def open(self, url):
        await super().open(url)
        await WorkableFiller._decline_cookies(self)
        # the questionnaire renders after Angular's first digest: wait until every question in #questions is on the page
        for _ in range(20):
            # the questionnaire: #questions on the AngularJS page, <script id=portal-data> on the React one 
            if await self._js("""(() => { let want = 0; try { const pd = document.getElementById('portal-data');
                  const qs = pd ? ((JSON.parse(pd.textContent || '{}').data || {}).questions || [])
                                : JSON.parse((document.getElementById('questions') || {}).value || '[]');
                  for (const s of qs)
                    want += (s.questions || []).filter(q => !q.type || ['text','paragraph','date','dropdown','multiplechoice','checkboxes','file'].includes(q.type.id)).length;
                  } catch (e) { return true; }
                  return new Set([...document.querySelectorAll('[name^="section_"]')].map(e => e.name)).size >= want; })()"""):
                break
            await self._sleep(0.5)
        # on the React page WITHOUT a questionnaire (portal-data has no questionnaireVersion
        # 2), Breezy renders Submit as type=submit and sends through the <form>'s own submit path; that submit reached
        # Breezy's server with name, e-mail, phone and résumé EMPTY ("A full name is required ...") although all were on
        # the page. With a questionnaire (version 2) Submit is type=button / apply, which works (8 sent). Until the
        # first path is understood, those forms are left for the candidate rather than filled and bounced again.
        if await self._js("""(() => { const pd = document.getElementById('portal-data'); if (!pd) return false;
                 const b = [...document.querySelectorAll('button')].find(b => b.getClientRects().length
                             && /^\\s*submit(\\s+(my\\s+|your\\s+)?application)?\\s*$/i.test(b.textContent || ''));
                 return !!b && b.type === 'submit'; })()"""):
            raise FillError("Breezy form without a questionnaire (its Submit sends the fields empty) — "
                            "not supported by the filler; apply by hand")
        # SAFETY / scope: a multi-step Breezy form hides later sections behind "Continue". Clicking through steps
        # is not done here — report it instead of filling a form whose later fields cannot be reached or verified.
        if await self._js("""[...document.querySelectorAll('button')].some(b => b.getClientRects().length
                               && /^\\s*continue\\s*$/i.test(b.textContent || ''))"""):
            raise FillError("Breezy multi-step form (a 'Continue' step) — not supported by the filler")

    async def fill_field(self, fld, a):
        if fld.name == "cSalary":
            await self._salary_in_inr_yearly()
        await super().fill_field(fld, a)
        if fld.name == "cAddress":       # Google Places opens a suggestion list over the next field: close it
            await self._key("Escape", "Escape", 27)

    async def _salary_in_inr_yearly(self):
        """React page : Desired Salary is an amount box beside a currency <select name=salaryCurrency>
        that defaults to US Dollar, and an unnamed period <select> that defaults to Yearly. The amount the schema
        asks for is a yearly INR number, so the currency is set to Indian Rupee first and both are checked: a
        rupee amount must never go out labelled as dollars, or as a monthly figure."""
        cur = "document.querySelector('select[name=\"salaryCurrency\"]')"
        per = "document.querySelector('select.salary-details:not([name]), select.salary-details[name=\"\"]')"
        if await self._js(f"!!{cur}") and await self._js(f"{cur}.value") != "INR":
            await self.fill_native_select_expr(cur, "Indian Rupee (₹)", "salaryCurrency")
            await self._sleep(random.uniform(0.3, 0.6))
        if await self._js(f"!!{cur}") and await self._js(f"{cur}.value") != "INR":
            raise FillError("cSalary: the salary currency did not change to Indian Rupee")
        if await self._js(f"!!{per}") and await self._js(f"{per}.value") != "yearly":
            raise FillError("cSalary: the salary period is not Yearly")
        self.log.append(("salaryCurrency", "select", "INR, yearly"))

    async def discover_fields(self, known):
        """Angular marks every control still blocking the submit with ng-invalid-required. Any such control the
        schema does not know (an SMS-consent box made required, a new widget) becomes a REQUIRED `unknown` field:
        never filled, but it holds the gate instead of letting a submit bounce. Honeypots are never listed."""
        out = []
        for d in json.loads(await self._js(f"""JSON.stringify([...document.querySelectorAll('form [name].ng-invalid-required')]
                .filter(e => e.type !== 'hidden' && (e.getClientRects().length || e.type === 'file')
                             && !/^(hp_|nickname_)/i.test(e.name) && !e.closest('[aria-hidden="true"]')
                             && !{json.dumps(sorted(known))}.includes(e.name))
                .map(e => {{ let h = null;
                    for (let x = e; x && !h; x = x.parentElement) {{ let p = x.previousElementSibling;
                      while (p && !h) {{ if (p.tagName === 'H3') h = p; p = p.previousElementSibling; }} }}
                    return {{name: e.name, label: ((h && h.textContent) || e.placeholder || e.name).replace(/\\s+/g, ' ').replace(/\\*\\s*$/, '').trim()}}; }})
                .filter((x, i, a) => a.findIndex(y => y.name === x.name) === i))""")):
            out.append(g.Field(name=d["name"], label=d["label"], type="unknown", required=True, options=[],
                               section="question", kind="unknown"))
        return out


class _SingleBox:
    async def tick_single_box(self, fld, a):
        """A single checkbox (terms / consent) is clicked on the BOX: its label holds links ("terms of use") that a
        click on the label's centre would open instead of ticking it. True when this field was one (handled)."""
        box = f"""(e => e && e.type === 'checkbox' && e.getClientRects().length ? e : null)({self._el(fld.name)})"""
        if not (fld.kind == "multi" and len(fld.options) == 1 and await self._js(f"!!{box}")):
            return False
        if not (a.value if isinstance(a.value, list) else [a.value])[0]:
            return True
        if not await self._js(f"{box}.checked"):
            await self._sleep(self.pacer.think())
            await self._click_node(box, f"{fld.name} (tick)")
            await self._sleep(random.uniform(0.2, 0.4))
        for _ in range(2):            # a widget re-render can swallow the first click: look again, click ONCE more
            if await self._js(f"{box}.checked"):
                break
            await self._sleep(random.uniform(0.6, 1.0))
            if not await self._js(f"{box}.checked"):
                await self._click_node(box, f"{fld.name} (tick, again)")
                await self._sleep(random.uniform(0.3, 0.5))
        if not await self._js(f"{box}.checked"):
            raise FillError(f"{fld.name}: the box did not take the tick")
        self.log.append((fld.name, "tick", fld.options[0][:60]))
        return True


class RippleHireFiller(_SingleBox, NativeFormFiller):
    """RippleHire (<co>.ripplehire.com/candidate/?token=<job token>#apply/job/<seq>): a jQuery app whose apply view is a
    plain form of NAMED controls — firstName, lastName, emailAddr, phoneNo (exactly 10 digits), gender,
    noticePeriodSelect, currencySymbol + currentCTC, resume (file), custom<N> company fields, termscondition — and
    a <button id=btn-submit-app>Submit Application</button>. No API for the form: schema_from_dom reads it."""
    READY_JS = "!!document.getElementById('emailAddr')"
    LABELS = {"emailAddr": "Email", "phoneNo": "Phone", "noticePeriodSelect": "Notice Period",
              "currencySymbol": "Currency of your current CTC", "currentCTC": "Current CTC (annual, INR)",
              "expYears": "Total experience (whole years)", "expMonths": "Total experience (months beyond the whole years)"}

    def form_url(self, meta, url):
        return re.sub(r"#.*$", "", url) + (f"#apply/job/{meta['job_seq']}" if meta.get("job_seq") else "")

    @staticmethod
    def _button_js(rx):
        return f"""[...document.querySelectorAll('button,a')].find(b => b.getClientRects().length && {rx}.test((b.textContent || '').trim())) || null"""

    async def open(self, url):
        """The hash route may show the job page first (its "Apply Now" opens the form) and some companies (UST) put
        their candidate privacy notice in front of the form: "I Agree" is the candidate's standing decision for data-privacy
        consent pages , clicked once, after reading time, inside a one-shot guard window."""
        apply_now, agree = self._button_js(r"/^apply\s+now$/i"), self._button_js(r"/^i\s+agree$/i")
        ready, self.READY_JS = self.READY_JS, f"{self.READY_JS} || !!({apply_now}) || !!({agree})"
        try:
            await super().open(url)
        finally:
            self.READY_JS = ready
        done = set()
        for _ in range(60):
            if await self._js(ready):
                return
            if "agree" not in done and await self._js(f"!!({agree})"):
                await self._sleep(self.pacer.page_read())          # a person reads the notice first
                await self._js("window.__fpAllow = 1")             # this one consent click only
                try:
                    await self._click_node(agree, "consent: I Agree")
                finally:
                    await self._js("window.__fpAllow = 0")
                done.add("agree")
                self.log.append(("<consent>", "privacy notice", "accepted (I Agree) — the candidate's standing decision"))
            elif "apply" not in done and await self._js(f"!!({apply_now})"):
                await self._click_node(apply_now, "Apply Now")
                done.add("apply")
            await self._sleep(0.5)
        raise FillError(f"form never rendered (steps taken: {sorted(done) or 'none'})")

    async def schema_from_dom(self):
        """Every visible named control of the apply form, with its label, required flag (class "required" /
        data-required=Y), options and kind. Single checkboxes (the terms box) are one-option multi fields."""
        rows = json.loads(await self._js("""JSON.stringify([...document.querySelectorAll('form input[name], form select[name], form textarea[name]')]
          .filter(e => e.type !== 'hidden' && e.type !== 'submit' && (e.getClientRects().length || e.type === 'file'))
          .map(e => { const g = e.closest('.form-group') || e.parentElement;
            const own = e.type === 'radio' ? (g && (g.querySelector('label.control-label') || g.querySelector('label[for="' + e.name + '"]')))
                                           : (e.labels && e.labels[0]);
            const lab = (own || (g && g.querySelector('label')) || {}).textContent || e.getAttribute('aria-label') || e.name;
            return {name: e.name, tag: e.tagName, type: e.type, label: lab.replace(/\\s+/g, ' ').replace(/[\\s:*]+$/, '').trim(),
                    required: e.required || e.classList.contains('required') || e.getAttribute('data-required') === 'Y',
                    options: e.tagName === 'SELECT' ? [...e.options].map(o => o.text.replace(/\\s+/g, ' ').trim()).filter(t => t && !/^select\\b/i.test(t))
                           : e.type === 'radio' ? [...document.querySelectorAll('input[type=radio][name="' + e.name + '"]')]
                                                    .map(i => ((i.closest('label') || {}).textContent || i.value).replace(/\\s+/g, ' ').trim())
                           : [],
                    cls: e.className || '', placeholder: e.placeholder || ''}; }))"""))
        out, seen = [], set()
        for d in rows:
            if d["name"] in seen:
                continue
            seen.add(d["name"])
            n, lab = d["name"], self.LABELS.get(d["name"]) or d["label"]
            if d["type"] == "file":
                kind, gtype = "file", "input_file"
            elif d["tag"] == "SELECT":
                kind, gtype = "select", "multi_value_single_select"
            elif d["type"] == "checkbox":
                kind, gtype = "multi", "multi_value_multi_select"
                d["options"] = [d["label"]]
            elif d["type"] == "radio":
                kind, gtype = "radio", "multi_value_single_select"
            elif d["tag"] == "TEXTAREA":
                kind, gtype = "textarea", "textarea"
            elif n == "phoneNo" or "phone" in d["cls"].split() or d["type"] == "tel":
                kind, gtype = "phone", "input_text"
            elif n == "emailAddr" or d["type"] == "email":
                kind, gtype = "email", "input_text"
            elif d["type"] == "number" or re.search(r"ctc|salary|amount", n, re.I) or re.search(r"amount", d["placeholder"], re.I):
                kind, gtype = "number", "input_text"        # an amount box takes digits: 2000000, not "20 LPA"
            else:
                kind, gtype = "text", "input_text"
            out.append(g.Field(name=n, label=lab, type=gtype, required=bool(d["required"]), options=d["options"],
                               section="eeo" if n == "gender" else "question", kind=kind))
        return out

    async def fill_field(self, fld, a):
        if not await self.tick_single_box(fld, a):
            await super().fill_field(fld, a)


class KekaFiller(_SingleBox, NativeFormFiller):
    """Keka Hire (<co>.keka.com/careers/applyjob/<id>): one jQuery form #jobApplicationForm of NAMED controls —
    firstName / middleName / lastName / email / gender; mobilePhone.countryCode (a <select> of "+91" …) +
    mobilePhone.number; workExperience.years + workExperience.months; currentSalary.currency + .amount and
    expectedSalary.amount (its currency box mirrors the current one); standardFields.<identifier>.answer for every
    other standard or company question; the résumé as input[type=file][data-field-identifier=resume]; a
    candidateConsent box; then a TEXT CAPTCHA (an image) and "Apply Now". The CAPTCHA is the candidate's to solve: Keka runs in
    hand-off mode only (HANDOFF_ATS) and submit refuses. Fields: the form API (meta["form_api"]: labels, kinds,
    required flags) mapped onto the rendered controls by schema_from_dom."""
    READY_JS = "!!document.querySelector('#jobApplicationForm [name=\"email\"]')"
    SUBMIT_RE = r"^\s*apply( now)?\s*$"
    _FILES = ("resume", "additionalDocuments")
    # API identifier -> (control name, label) where the page splits or renames it
    _SPLIT = {"phone": [("mobilePhone.number", "Mobile Phone", "phone")],
              "workExperience": [("workExperience.years", "Total experience (whole years)", "number"),
                                 ("workExperience.months", "Total experience (months beyond the whole years)", "select")],
              "currentSalary": [("currentSalary.amount", "Current Salary (annual CTC, INR)", "number")],
              "expectedSalary": [("expectedSalary.amount", "Expected Salary (annual CTC, INR)", "number")]}

    def form_url(self, meta, url):
        return f"https://{meta['token']}.keka.com/careers/applyjob/{meta['job_id']}"

    def _el_js(self, n):
        # the résumé / documents inputs have no name: addressed by data-field-identifier (the visible one first)
        return f"""(n => ['resume', 'additionalDocuments'].includes(n)
            ? ([...document.querySelectorAll('input[type=file][data-field-identifier="' + n + '"]')]
                 .sort((a, b) => (b.getClientRects().length ? 1 : 0) - (a.getClientRects().length ? 1 : 0))[0] || null)
            : ({super()._el_js('n')}))({n})"""

    async def submit(self, company, fetch_code):
        raise FillError("Keka ends in a text CAPTCHA: hand-off only — never submitted automatically")

    async def schema_from_dom(self):
        dom = json.loads(await self._js("""JSON.stringify((() => { const f = document.getElementById('jobApplicationForm'); const out = {};
          if (!f) return out;
          for (const e of f.querySelectorAll('input[name], select[name], textarea[name]')) {
            if (e.type === 'hidden' || !e.getClientRects().length || e.name in out) continue;
            const g = e.closest('.form-group') || e.parentElement;
            out[e.name] = {tag: e.tagName, type: e.type, ro: e.readOnly,
                           label: ((g && g.querySelector('label')) || {}).textContent ? g.querySelector('label').textContent.replace(/\\s+/g, ' ').trim() : '',
                           options: e.tagName === 'SELECT' ? [...e.options].map(o => o.text.replace(/\\s+/g, ' ').trim())
                                                               .filter(t => t && !/^select( an)? option$/i.test(t)) : [],
                           text: e.type === 'checkbox' ? ((e.closest('label') || e.parentElement).innerText || '').replace(/\\s+/g, ' ').trim() : ''};
          }
          out.__files = [...f.querySelectorAll('input[type=file][data-field-identifier]')].map(e => e.getAttribute('data-field-identifier'));
          out.__skills = !!document.getElementById('skills');
          return out; })())"""))
        api = (getattr(self, "meta", None) or {}).get("form_api") or []
        out = []

        def add(name, label, kind, required, options=()):
            gtype = {"select": "multi_value_single_select", "file": "input_file", "textarea": "textarea",
                     "multi": "multi_value_multi_select"}.get(kind, "input_text")
            out.append(g.Field(name=name, label=label, type=gtype, required=required, options=list(options),
                               section="eeo" if name == "gender" else "question", kind=kind))

        for x in api:
            i, req = x["id"], x["required"]
            if i in self._SPLIT:
                for k, (name, lab, kind) in enumerate(self._SPLIT[i]):
                    d = dom.get(name)
                    if d:
                        add(name, lab, kind, req and k == 0, d["options"] if kind == "select" else ())
                continue
            if i in self._FILES:
                if i in dom.get("__files", []):
                    add(i, x["label"], "file", req)
                continue
            if i == "skills" or i in ("experienceDetails", "educationDetails"):
                if req:               # a chips box / repeatable blocks: the candidate's to fill in the hand-off tab
                    add(i, x["label"], "unknown", True)
                continue
            name = i if i in dom else f"standardFields.{i}.answer"
            d = dom.get(name)
            if not d:
                if req:
                    add(name, x["label"], "unknown", True)    # required but not rendered: never silently passed
                continue
            kind = ("select" if d["tag"] == "SELECT" else "textarea" if d["tag"] == "TEXTAREA"
                    else "email" if d["type"] == "email" else "number" if d["type"] == "number" or x["kind"] == "number"
                    else "date" if x["kind"] == "date" else "text")
            add(name, x["label"], kind, req or d["label"].endswith("*"), d["options"] if kind == "select" else ())
        if "candidateConsent" in dom:
            txt = dom["candidateConsent"]["text"] or "I consent to the processing of my personal data for this application"
            add("candidateConsent", txt, "multi", True, [txt])
        return out

    async def fill_field(self, fld, a):
        one = a.value[0] if isinstance(a.value, list) else a.value
        if await self.tick_single_box(fld, a):
            return
        if fld.name == "mobilePhone.number":
            await self.fill_native_select_expr(self._el("mobilePhone.countryCode"), "+91", "mobilePhone.countryCode")
            num = str(one).strip()
            m = re.match(r"^\+?91[\s-]*(.+)$", num)
            return await self.fill_text_expr(self._el(fld.name), re.sub(r"\D", "", m.group(1)) if m else num, fld.name)
        if fld.name in ("currentSalary.amount", "expectedSalary.amount"):
            cur = self._el("currentSalary.currency")          # the amounts are INR; the expected box follows this one
            if await self._js(f"(s => !!s && s.tagName === 'SELECT' && (s.options[s.selectedIndex] || {{}}).text !== 'INR')({cur})"):
                await self.fill_native_select_expr(cur, "INR", "currentSalary.currency")
        if fld.kind == "date" and await self._js(f"(e => !!e && e.readOnly)({self._el(fld.name)})"):
            raise FillError(f"{fld.name}: a calendar picker — pick {one} in the hand-off tab")
        await super().fill_field(fld, a)

    # the uploaded file's name lands in a read-only box (resume.fileName / additionalDocuments[0].fileName), not in
    # the page text the generic upload check reads
    _FILE_NAME = """(id => ([...document.querySelectorAll('#jobApplicationForm input[name]')]
                       .find(i => i.name.startsWith(id) && /fileName$/.test(i.name)) || {}).value || '')"""

    async def upload_expr(self, expr, path, what):
        """Upload, then wait for Keka to store the file AND to finish reading the résumé: its parser fills name,
        phone and experience boxes from the file a moment later — the fields typed after this overwrite those
        guesses, and after_fill clears the ones meant to stay empty."""
        path = os.path.abspath(path)
        if not os.path.exists(path):
            raise FillError(f"file missing: {path}")
        await self._sleep(self.pacer.upload())
        r = await self._send("Runtime.evaluate", {"expression": expr, "returnByValue": False})
        oid = r.get("result", {}).get("objectId")
        if not oid:
            raise FillError(f"file input {what} not found")
        await self._send("DOM.setFileInputFiles", {"files": [path], "objectId": oid})
        base = os.path.basename(path)
        for _ in range(60):
            await self._sleep(0.5)
            if base in (await self._js(f"{self._FILE_NAME}({json.dumps(what)})") or ""):
                break
        else:
            raise FillError(f"{what}: Keka did not take {base!r}")
        await self._sleep(random.uniform(3.0, 4.0))          # the résumé parser fills the form now
        self.log.append((what, "upload", base))

    async def after_fill(self, fields, answers, fillable):
        """Boxes the résumé parser filled that the answer sheet leaves EMPTY (Pramana: its parser put a surname into
        Middle Name) are cleared: only what the sheet says goes into the form."""
        for x in fields:
            if x.kind not in ("text", "number", "textarea", "email") or fillable(answers.get(x.name)):
                continue
            el = self._el(x.name)
            if not await self._js(f"(e => !!e && !e.readOnly && (e.value || '').trim().length > 0)({el})"):
                continue
            was = await self._js(f"{el}.value")
            await self._click_node(el, x.name)
            await self._clear_focused()
            self.log.append((x.name, "clear", f"résumé-parser text removed ({str(was)[:30]!r})"))

    async def read_fields(self, fields, files):
        got = await super().read_fields(fields, files)
        for x in fields:
            if x.name == "candidateConsent":   # the consent box has no <label>: read as ticked / not
                got[x.name] = x.options[:1] if await self._js(f"(e => !!e && e.checked)({self._el(x.name)})") else []
            elif x.name in files:
                v = await self._js(f"{self._FILE_NAME}({json.dumps(x.name)})") or ""
                got[x.name] = files[x.name] if files[x.name] in v else v
        return got


class JazzHRFiller(_SingleBox, NativeFormFiller):
    """JazzHR (<co>.applytojob.com/apply/<code>/<slug>): one server-rendered form #form_submit_new_resume of NAMED
    controls — resumator-firstname / lastname / email / phone / address / city / state / postal / linkedin / salary /
    start (a datepicker text box, typed MM/DD/YYYY) / relocate / citizen / over18 … -value, the résumé in
    resumator-resume-value, company questions as resumator-questionnaire[<id>] (a <select>, a <textarea>, or — for a
    checkbox list — a hidden answer box beside boxes resumator-checkbox-<id>-<n>, each with its own name). The form
    ends in a reCAPTCHA checkbox: hand-off only (HANDOFF_ATS); submit refuses. Its tracking-consent banner is
    answered "Reject All" (only the essential cookies)."""
    READY_JS = "!!document.getElementById('resumator-email-value')"
    LABELS = {"resumator-address-value": "Street address", "resumator-city-value": "City",
              "resumator-state-value": "State/Province", "resumator-postal-value": "Postal code"}

    def form_url(self, meta, url):
        return re.sub(r"[?#].*$", "", url)

    def _el_js(self, n):
        # a checkbox-list question's answer box is HIDDEN (the page's script fills it from the boxes): the list's
        # first box stands for it (present / in order)
        return f"""(n => {{ const m = /^resumator-questionnaire\\[(\\d+)\\]$/.exec(n);
            if (m && document.querySelector('input[type=hidden][name="' + CSS.escape(n) + '"]'))
              return document.querySelector('input[type=checkbox][id^="resumator-checkbox-' + m[1] + '-"]');
            return {super()._el_js('n')}; }})({n})"""

    async def open(self, url):
        await super().open(url)
        reject = """[...document.querySelectorAll('button.tracking-consent-button')].find(b => b.getClientRects().length
                      && /^\\s*reject all\\s*$/i.test(b.textContent || '')) || null"""
        if await self._js(f"!!({reject})"):
            await self._click_node(reject, "cookie banner: Reject All")
            self.log.append(("<cookies>", "banner", "Reject All (essential cookies only)"))
            await self._sleep(random.uniform(0.4, 0.8))

    async def submit(self, company, fetch_code):
        raise FillError("JazzHR ends in a reCAPTCHA: hand-off only — never submitted automatically")

    async def upload_expr(self, expr, path, what):
        """A plain multipart form: the file input itself holds the résumé (the page shows no file name)."""
        path = os.path.abspath(path)
        if not os.path.exists(path):
            raise FillError(f"file missing: {path}")
        await self._sleep(self.pacer.upload())
        r = await self._send("Runtime.evaluate", {"expression": expr, "returnByValue": False})
        oid = r.get("result", {}).get("objectId")
        if not oid:
            raise FillError(f"file input {what} not found")
        await self._send("DOM.setFileInputFiles", {"files": [path], "objectId": oid})
        base = os.path.basename(path)
        for _ in range(20):
            await self._sleep(0.5)
            if await self._js(f"(e => !!e && !!e.files && e.files.length === 1 && e.files[0].name === {json.dumps(base)})({expr})"):
                self.log.append((what, "upload", base))
                return
        raise FillError(f"{what}: the file input did not take {base!r}")

    async def fill_date_input(self, name, iso):
        """Its jQuery UI datepicker accepts only the characters of ITS format ("yy-mm-dd": a "/" is dropped):
        typed in that format."""
        fmt = await self._js(f"""(e => {{ try {{ return window.jQuery(e).datepicker('option', 'dateFormat'); }} catch (x) {{ return null; }} }})({self._el(name)})""")
        y, m, d = iso.strip().split("-")
        text = {"yy-mm-dd": f"{y}-{m}-{d}", "mm/dd/yy": f"{m}/{d}/{y}", "dd/mm/yy": f"{d}/{m}/{y}",
                "dd-mm-yy": f"{d}-{m}-{y}", "mm-dd-yy": f"{m}-{d}-{y}"}.get(fmt or "")
        if not text:
            return await super().fill_date_input(name, iso)
        await self.fill_text_expr(self._el(name), text, name)
        await self._key("Escape", "Escape", 27)         # close the calendar it opened
        self.log.append((name, "date", f"{iso} as {text}"))

    _BOXES = """(q => [...document.querySelectorAll('input[type=checkbox][id^="resumator-checkbox-' + q + '-"]')])"""
    _BOX_TEXT = """(b => ((document.querySelector('label[for="' + b.id + '"]') || b.closest('label') || {}).textContent || b.value || '')
                          .replace(/\\s+/g, ' ').trim())"""

    async def schema_from_dom(self):
        rows = json.loads(await self._js(f"""JSON.stringify((() => {{ const f = document.getElementById('form_submit_new_resume')
              || document.querySelector('form'); if (!f) return [];
          const boxes = {self._BOXES}, text = {self._BOX_TEXT};
          return [...f.querySelectorAll('input[name], select[name], textarea[name]')].filter(e => {{
              if (/^resumator-checkbox-|^g-recaptcha/.test(e.name)) return false;
              if (e.type === 'hidden') return e.classList.contains('resumator-questionnaire-checkbox-answer');
              return e.type !== 'submit' && (e.getClientRects().length || e.type === 'file'); }})
            .map(e => {{ const g = e.closest('.form-group') || e.parentElement;
              const lab = (e.labels && e.labels[0]) || document.getElementById(e.id + '-label') || (g && g.querySelector('label'));
              const raw = lab ? lab.textContent : '';
              const q = (/\\[(\\d+)\\]/.exec(e.name) || [])[1];
              return {{name: e.name, tag: e.tagName, type: e.type, placeholder: e.placeholder || '', cls: e.className || '',
                       label: raw.replace(/\\s+/g, ' ').replace(/[\\s:*]+$/, '').trim(),
                       required: /\\*\\s*$/.test(raw.trim()) || !!(lab && lab.querySelector('.asterisk')) || e.required,
                       options: e.tagName === 'SELECT' ? [...e.options].filter(o => o.value && o.value !== 'resumator_no_selection')
                                                          .map(o => o.text.replace(/\\s+/g, ' ').trim())
                              : e.type === 'hidden' && q ? boxes(q).map(text) : []}}; }}); }})())"""))
        out, seen = [], set()
        for d in rows:
            if d["name"] in seen:
                continue
            seen.add(d["name"])
            n = d["name"]
            lab = self.LABELS.get(n) or d["label"] or d["placeholder"] or n
            if d["type"] == "file":
                kind, gtype = "file", "input_file"
            elif d["type"] == "hidden":
                kind, gtype = "multi", "multi_value_multi_select"
            elif d["tag"] == "SELECT":
                kind, gtype = "select", "multi_value_single_select"
            elif d["tag"] == "TEXTAREA":
                kind, gtype = "textarea", "textarea"
            elif d["type"] == "tel" or n == "resumator-phone-value":
                kind, gtype = "phone", "input_text"
            elif d["type"] == "email":
                kind, gtype = "email", "input_text"
            elif "resumator-datepicker" in d["cls"]:
                kind, gtype = "date", "input_text"
            elif n == "resumator-linkedin-value":
                kind, gtype = "url", "input_text"
            else:
                kind, gtype = "text", "input_text"
            if n in ("resumator-address-value", "resumator-city-value", "resumator-state-value", "resumator-postal-value"):
                d["required"] = d["required"] or bool(rows and any(r["name"] == "resumator-address-value" and r["required"] for r in rows))
            out.append(g.Field(name=n, label=lab, type=gtype, required=bool(d["required"]), options=d["options"],
                               section="question", kind=kind))
        return out

    def _qid(self, name):
        m = re.fullmatch(r"resumator-questionnaire\[(\d+)\]", name)
        return m.group(1) if m else None

    async def fill_field(self, fld, a):
        q = self._qid(fld.name)
        if fld.kind == "multi" and q and not await self._js(f"!!document.querySelector('input[type=checkbox][name=\"{fld.name}\"]')"):
            for want in (a.value if isinstance(a.value, list) else [a.value]):
                w = json.dumps(re.sub(r"\s+", " ", str(want)).strip().lower())
                box = f"""({self._BOXES}({json.dumps(q)}).find(b => {self._BOX_TEXT}(b).toLowerCase() === {w}) || null)"""
                if await self._js(f"!({box})"):
                    raise FillError(f"{fld.name}: no option exactly {str(want)[:60]!r}")
                if await self._js(f"{box}.checked"):
                    continue
                await self._sleep(self.pacer.think())
                await self._click_node(box, f"{fld.name} = {str(want)[:30]!r}")
                await self._sleep(random.uniform(0.2, 0.4))
                if not await self._js(f"{box}.checked"):
                    raise FillError(f"{fld.name}: {str(want)[:30]!r} did not take after the click")
                self.log.append((fld.name, "tick", str(want)[:60]))
            return
        if await self.tick_single_box(fld, a):
            return
        await super().fill_field(fld, a)

    async def read_fields(self, fields, files):
        got = await super().read_fields(fields, files)
        for x in fields:
            q = self._qid(x.name)
            if x.name in files:
                got[x.name] = await self._js(f"(e => !!e && e.files && e.files[0] ? e.files[0].name : '')({self._el(x.name)})") or ""
            elif x.kind == "multi" and q:
                got[x.name] = json.loads(await self._js(f"JSON.stringify({self._BOXES}({json.dumps(q)}).filter(b => b.checked).map({self._BOX_TEXT}))"))
        return got


class DayforceFiller(_SingleBox, NativeFormFiller):
    """Dayforce (jobs.dayforcehcm.com/en-US/<client>/<board>/jobs/<id>): a Next.js + Ant Design wizard reached by
    /apply?flowSelection=true -> "Apply without an Account" (never an account, never a sign-in). Steps: Candidate
    Info (personal info, résumé upload — it goes to Dayforce's file service and is parsed into the form — and the
    optional Education / Employment History editors, closed with their Cancel), one or more Questionnaires, then
    Submit (the Candidate Acknowledgement box + "Submit"). "Next" only validates (POST validatesections) and moves
    on; nothing is saved before Submit. Dropdowns are Ant selects (typed to search, then the option whose text is
    EXACTLY the answer is clicked). Questions are found by their label text (meta["df_questions"]). Submit runs an
    INVISIBLE reCAPTCHA: a challenge is recorded as a CAPTCHA, never solved. Success = /apply/success; the page
    footer says "Thank you for your application!" on every step, so text alone never counts."""
    READY_JS = ("/apply without an account/i.test(document.body.innerText || '') "
                "|| !!document.getElementById('jobPostingApplication_personalInfo_email')")
    FORM_JS = "!!document.getElementById('jobPostingApplication_personalInfo_email')"
    SUBMIT_RE = r"^\s*submit(\s+application)?\s*$"
    CONFIRM_URL_RE = r"/apply/success\b"
    NEXT_JS = """[...document.querySelectorAll('button')].filter(b => b.getClientRects().length && !b.disabled
                   && /^\\s*next\\s*$/i.test(b.textContent || ''))[0] || null"""
    PI = "jobPostingApplication_personalInfo_"
    DROP = """[...document.querySelectorAll('.ant-select-dropdown')].filter(d => d.getClientRects().length
                && !d.classList.contains('ant-select-dropdown-hidden'))"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._snap, self._next_tries, self._typed = {}, 0, {}

    def form_url(self, meta, url):
        ns, path = meta["token"], meta["job_id"]
        return f"https://jobs.dayforcehcm.com/en-US/{ns}/{path}/apply?flowSelection=true"

    def _questions(self):
        return json.dumps((getattr(self, "meta", None) or {}).get("df_questions") or {})

    def _positions(self):
        return json.dumps((getattr(self, "meta", None) or {}).get("df_pos") or {})

    # the control standing for a field: personal info by id; a question by its label's text (the .ant-form-item)
    def _item_js(self, n):
        return f"""(n => {{ const Q = {self._questions()}, P = {self._positions()}; const norm = s => (s || '').replace(/\\s+/g, ' ').replace(/[\\s*:]+$/, '').trim().toLowerCase();
            const p = P[n];
            if (p) {{ const pre = 'jobPostingApplication_sections_' + p[0] + '_questionnaire_questions_' + p[1] + '_';
              // the visible one: a step can keep hidden copies of the same controls
              const it = [...document.querySelectorAll('[id^="' + pre + '"], [name="sections,' + p[0] + ',questionnaire,questions,' + p[1] + ',selectedOption"]')]
                           .map(e => e.closest('.ant-form-item')).find(i => i && i.getClientRects().length);
              if (it) return it; }}
            if (!(n in Q)) return null; const want = norm(Q[n]).slice(0, 90);
            return [...document.querySelectorAll('.ant-form-item')].find(it => it.getClientRects().length
                     && norm((it.querySelector('.ant-form-item-label') || {{}}).innerText).startsWith(want)) || null; }})({n})"""

    def _el_js(self, n):
        return f"""(n => {{ if (n.startsWith('pi.')) return document.getElementById('{self.PI}' + n.slice(3));
            if (n === 'df.resume') return document.getElementById('jobPostingApplication_files_resume');
            if (n === 'df.ack') return document.getElementById('jobPostingApplication_userAcknowledged');
            if (n.startsWith('q.')) {{ const it = {self._item_js('n')};
              return it ? it.querySelector('input[type=radio], input[type=checkbox], textarea, input[type=search], input[type=text], input[type=number]') : null; }}
            return null; }})({n})"""

    async def open(self, url):
        await super().open(url)
        reject = """[...document.querySelectorAll('button')].find(b => b.getClientRects().length && /^\\s*reject( all)?\\s*$/i.test(b.textContent || '')) || null"""
        if await self._js(f"!!({reject})"):
            await self._click_node(reject, "cookie banner: Reject")
            self.log.append(("<cookies>", "banner", "Reject (essential cookies only)"))
            await self._sleep(random.uniform(0.4, 0.8))
        if not await self._js(self.FORM_JS):
            noacct = """[...document.querySelectorAll('button,a')].find(b => b.getClientRects().length && /^\\s*apply without an account\\s*$/i.test(b.textContent || '')) || null"""
            if not await self._js(f"!!({noacct})"):
                raise FillError("Dayforce: no 'Apply without an Account' — this board needs an account (never created)")
            await self._sleep(self.pacer.think())
            await self._click_node(noacct, "Apply without an Account")
            for _ in range(40):
                await self._sleep(0.5)
                if await self._js(f"{self.FORM_JS} || !!({self.PRIVACY_JS})"):
                    break
            else:
                raise FillError("Dayforce: the application form did not load")
        await self._cookie_centre(wait=5.0)
        await self._accept_privacy()
        await self._decline_sms()
        await self._cookie_centre(wait=0.0)
        await self._sleep(self.pacer.page_read())
        # the optional Education / Employment History editors open with one EMPTY entry whose required fields
        # would stop "Next": closed with their own Cancel (the résumé carries that history)
        closed = await self._js("""(() => { let k = 0;
            for (const b of [...document.querySelectorAll('button[type=reset]')].filter(b => b.getClientRects().length && /^\\s*cancel\\s*$/i.test(b.textContent || ''))) {
              const f = b.closest('form'); if (f && f.querySelector('[id*="_educationHistory_"], [id*="_workHistory_"]')) { b.click(); k++; } }
            return k; })()""")
        if closed:
            self.log.append(("<history>", "cancel", f"{closed} empty history editor(s) closed"))

    # a board with its privacy policy on (NAVEX) shows it in a modal over the form: "I agree to the Privacy
    # Statement" + Save. The candidate's standing decision : data-privacy consent pages are accepted. Save is a
    # form submit, so it gets the guard's one-shot window; Escape is never pressed there (its Cancel hung Chrome)
    PRIVACY_JS = """[...document.querySelectorAll('.ant-modal')].find(m => m.getClientRects().length
                     && /privacy (statement|policy|notice)/i.test(m.innerText || '') && m.querySelector('input[type=checkbox]')) || null"""

    async def _accept_privacy(self):
        if not await self._js(f"!!({self.PRIVACY_JS})"):
            return
        box = f"({self.PRIVACY_JS}).querySelector('input[type=checkbox]')"
        save = f"""([...({self.PRIVACY_JS}).querySelectorAll('button')].find(b => /^\\s*(save|accept|i agree|agree|continue)\\s*$/i.test(b.textContent || '')) || null)"""
        await self._sleep(self.pacer.page_read())                 # a person reads the notice first
        if not await self._js(f"{box}.checked"):
            await self._click_node(box, "privacy statement: I agree")
            await self._sleep(random.uniform(0.3, 0.6))
        if not await self._js(f"{box}.checked") or not await self._js(f"!!{save} && !{save}.disabled"):
            raise FillError("Dayforce privacy statement: the agree box / Save did not enable — left for you")
        await self._js("window.__fpAllow = 1")                     # this one consent click only
        try:
            await self._click_node(save, "privacy statement: Save")
        finally:
            await self._js("window.__fpAllow = 0")
        for _ in range(30):
            await self._sleep(0.5)
            if not await self._js(f"!!({self.PRIVACY_JS})") and await self._js(self.FORM_JS):
                break
        else:
            raise FillError("Dayforce: the form did not appear after the privacy statement")
        self.log.append(("<consent>", "privacy statement", "accepted (I agree + Save) — the candidate's standing decision"))

    # with no cookie choice saved, Dayforce opens its
    # "Cookie Preference Center" (a Radix dialog) ~1.5 s after "Apply without an Account". It hides the form from the
    # filler (aria-hidden, body pointer-events none: every box read as a hidden trap, every click "would hit a
    # different element") and the résumé parse's KUMAR / ALEX / RAO stayed in the name boxes. The privacy-
    # preserving choice closes it: "Disable All" (only the required cookies stay on) + "Save". Checked on the test
    # after Save the e-mail box is reachable.
    COOKIE_JS = """[...document.querySelectorAll('[role=dialog]')].find(d => d.getClientRects().length
                    && /cookie preference/i.test(d.innerText || '')) || null"""

    async def _cookie_centre(self, wait=0.0):
        for _ in range(max(1, int(wait / 0.5))):
            if await self._js(f"!!({self.COOKIE_JS})"):
                break
            await self._sleep(0.5)
        else:
            if not await self._js(f"!!({self.COOKIE_JS})"):
                return
        btn = lambda rx: f"""([...({self.COOKIE_JS}).querySelectorAll('button')].find(b => /{rx}/i.test(b.textContent || '')) || null)"""
        off, save = btn(r"^\s*disable all\s*$"), btn(r"^\s*(save|save (settings|preferences)|confirm (my )?choices)\s*$")
        if not await self._js(f"!!{off} && !!{save}"):
            raise FillError("Dayforce cookie preferences: no 'Disable All' / 'Save' — left for you")
        await self._sleep(self.pacer.think())
        await self._click_node(off, "cookie preferences: Disable All")
        await self._sleep(random.uniform(0.4, 0.8))
        await self._js("window.__fpAllow = 1")                     # this one click only (Save may be a form submit)
        try:
            await self._click_node(save, "cookie preferences: Save")
        finally:
            await self._js("window.__fpAllow = 0")
        for _ in range(20):
            await self._sleep(0.5)
            if not await self._js(f"!!({self.COOKIE_JS})"):
                break
        else:
            raise FillError("Dayforce: the cookie preferences dialog did not close")
        self.log.append(("<cookies>", "preference centre", "Disable All + Save (required cookies only)"))

    # boards with an SMS provider (NAVEX) then ask for SMS consent in a dialog: an optional opt-in to messages —
    # "I do not consent" (its default) is kept and saved; only the application's own consents are given
    SMS_JS = """[...document.querySelectorAll('[role=dialog], [id^="radix-"]')].find(d => d.getClientRects().length
                 && /SMS\\) Consent|consent to receive SMS/i.test(d.innerText || '') && d.querySelector('input[type=radio]')) || null"""

    async def _decline_sms(self):
        for _ in range(6):                         # it opens a moment after the privacy statement closes
            if await self._js(f"!!({self.SMS_JS})"):
                break
            await self._sleep(0.5)
        else:
            return
        no = f"""([...({self.SMS_JS}).querySelectorAll('input[type=radio]')].find(i => /do not consent/i.test((i.closest('label') || i.parentElement.parentElement || i.parentElement).innerText || '')
                   || (i.id && /do not consent/i.test((document.querySelector('label[for="' + i.id + '"]') || {{}}).textContent || '')) || i.value === 'no') || null)"""
        if not await self._js(f"!!{no}"):
            raise FillError("Dayforce SMS consent: no 'do not consent' option — left for you")
        await self._sleep(self.pacer.think())
        if not await self._js(f"{no}.checked"):
            lab = f"""((i => document.querySelector('label[for="' + i.id + '"]') || i.closest('label') || i)({no}))"""
            await self._click_node(lab, "SMS consent: I do not consent", any_element=True)
            await self._sleep(random.uniform(0.3, 0.5))
        if not await self._js(f"{no}.checked"):
            raise FillError("Dayforce SMS consent: 'I do not consent' did not take")
        save = f"""([...({self.SMS_JS}).querySelectorAll('button')].find(b => /^\\s*save\\s*$/i.test(b.textContent || '')) || null)"""
        await self._js("window.__fpAllow = 1")
        try:
            await self._click_node(save, "SMS consent: Save")
        finally:
            await self._js("window.__fpAllow = 0")
        for _ in range(20):
            await self._sleep(0.5)
            if not await self._js(f"!!({self.SMS_JS})"):
                break
        else:
            raise FillError("Dayforce: the SMS consent dialog did not close")
        self.log.append(("<consent>", "SMS messages", "declined (I do not consent) — optional opt-in"))

    async def present_in_order(self, names):
        got = await super().present_in_order(names)
        # the résumé first: its parse fills the personal fields, which are then typed over with the sheet's answers
        return (["df.resume"] if "df.resume" in got else []) + [n for n in got if n != "df.resume"]

    async def submit(self, company, fetch_code):
        if await self._js(f"!!({self.NEXT_JS})"):
            raise FillError("Dayforce: not on the Submit step yet — refusing to submit")
        return await super().submit(company, fetch_code)

    async def _ant_pick(self, sel_expr, want, what, query=None, shows=None):
        """An Ant Design select: open it, type to narrow it when it searches, click the option whose text is
        EXACTLY `want` (the dial-code list reads '🇮🇳 +91 India': it ends with it). Verified on the selection."""
        box = f"""((e => e ? e.closest('.ant-select') : null)({sel_expr}))"""
        if not await self._js(f"!!{box}"):
            raise FillError(f"{what}: dropdown not found")
        shown = f"""((s => {{ const i = s && s.querySelector('.ant-select-selection-item');
                        return i ? (i.getAttribute('title') || i.textContent || '').trim() : ''; }})({box}))"""
        w = json.dumps(want)
        ok = lambda t: (t or "").endswith(want) or bool(shows and shows in (t or ""))   # a dial code shows only '🇮🇳 +91'
        if ok(await self._js(shown)):
            return
        await self._sleep(self.pacer.think())
        await self._click_node(f"{box}.querySelector('.ant-select-selector')", what, any_element=True)
        await self._sleep(random.uniform(0.4, 0.7))
        if query and await self._js(f"{box}.classList.contains('ant-select-show-search')"):
            await self._type(query)
        opt = f"""({self.DROP}.flatMap(d => [...d.querySelectorAll('.ant-select-item-option')])
                    .find(o => {{ const t = (o.getAttribute('title') || o.textContent || '').replace(/\\s+/g, ' ').trim(); return t === {w} || t.endsWith(' ' + {w}); }}) || null)"""
        for _ in range(15):
            await self._sleep(0.4)
            if await self._js(f"!!{opt}"):
                break
        else:
            seen = await self._js(f"JSON.stringify({self.DROP}.flatMap(d => [...d.querySelectorAll('.ant-select-item-option')]).map(o => (o.getAttribute('title') || o.textContent || '').trim()).slice(0, 8))")
            await self._key("Escape", "Escape", 27)
            raise FillError(f"{what}: no option exactly {want!r} (saw {seen}) — refusing to guess")
        await self._sleep(random.uniform(0.3, 0.6))
        await self._click_node(opt, f"{what} = {want[:30]!r}", block="nearest", any_element=True)
        for _ in range(10):
            await self._sleep(0.3)
            if ok(await self._js(shown)):
                self.log.append((what, "select", want))
                return
        raise FillError(f"{what}: picked {want!r} but the box shows {await self._js(shown)!r}")

    async def upload_expr(self, expr, path, what):
        path = os.path.abspath(path)
        if not os.path.exists(path):
            raise FillError(f"file missing: {path}")
        await self._sleep(self.pacer.upload())
        r = await self._send("Runtime.evaluate", {"expression": expr, "returnByValue": False})
        oid = r.get("result", {}).get("objectId")
        if not oid:
            raise FillError(f"file input {what} not found")
        await self._send("DOM.setFileInputFiles", {"files": [path], "objectId": oid})
        base = os.path.basename(path)
        for _ in range(60):
            await self._sleep(0.5)
            if base in (await self._js("[...document.querySelectorAll('.ant-upload-list')].map(l => l.innerText).join(' ')") or ""):
                break
        else:
            raise FillError(f"{what}: Dayforce did not take {base!r}")
        await self._sleep(random.uniform(3.0, 4.0))          # its parse fills the form now
        for _ in range(16):                                    # ... sometimes later: wait for it (up to ~8 s more)
            if await self._js(f"!!(document.getElementById('{self.PI}firstName') || {{}}).value"):
                break
            await self._sleep(0.5)
        # the parse's guesses are discarded: only the sheet's answers go in (typed next, top to bottom)
        for fid in json.loads(await self._js(f"""JSON.stringify([...document.querySelectorAll('input[id^="{self.PI}"]')]
                .filter(e => e.type === 'text' && !e.readOnly && e.getClientRects().length && (e.value || '').trim()).map(e => e.id))""")):
            await self._click_node(f"document.getElementById({json.dumps(fid)})", fid)
            await self._clear_focused()
        self.log.append((what, "upload", base))

    async def fill_field(self, fld, a):
        one = a.value[0] if isinstance(a.value, list) else a.value
        n = fld.name
        if n == "df.ack":
            if not await self.tick_single_box(fld, a):
                raise FillError("df.ack: the acknowledgement box is not on this step")
            return
        if n.startswith("pi.") and n[3:] in g.DF_SELECTS:
            q = None if n[3:] in ("preferredContactMethod", "candidateSource", "prefix", "suffix") else str(one)
            return await self._ant_pick(self._el(n), str(one), n, query=q)
        if n == "pi.mobilePhone":
            dial = f"""((e => e ? (e.closest('.ant-form-item') || e.parentElement).querySelector('.ant-select input') : null)({self._el(n)}))"""
            if await self._js(f"!!{dial}"):
                await self._ant_pick(dial, "+91 India", "mobile dial code", query="India", shows="+91")
            num = str(one).strip()
            m = re.match(r"^\+?91[\s-]*(.+)$", num)
            return await self.fill_text_expr(self._el(n), re.sub(r"\D", "", m.group(1)) if m else num, n)
        if n.startswith("q."):
            item = self._item_js(json.dumps(n))
            if not await self._js(f"!!{item}"):
                raise FillError(f"{n}: question not on this step")
            if fld.kind == "radio":
                w = json.dumps(re.sub(r"\s+", " ", str(one)).strip())
                lab = f"""([...{item}.querySelectorAll('label.ant-radio-wrapper, label')].find(l => (l.innerText || '').replace(/\\s+/g, ' ').trim() === {w}) || null)"""
                if not await self._js(f"!!{lab}"):
                    raise FillError(f"{n}: no option exactly {str(one)[:50]!r}")
                if await self._js(f"!!({lab}).querySelector('input:checked')"):
                    return
                await self._sleep(self.pacer.think())
                await self._click_node(lab, f"{n} = {str(one)[:30]!r}", any_element=True)
                await self._sleep(random.uniform(0.2, 0.4))
                if not await self._js(f"!!({lab}).querySelector('input:checked')"):
                    raise FillError(f"{n}: {str(one)[:30]!r} did not take after the click")
                self.log.append((n, "radio", str(one)[:60]))
                return
            if fld.kind == "select":
                return await self._ant_pick(f"{item}.querySelector('.ant-select input')", str(one), n)
            if fld.kind == "multi":
                for want in (a.value if isinstance(a.value, list) else [a.value]):
                    w = json.dumps(re.sub(r"\s+", " ", str(want)).strip())
                    lab = f"""([...{item}.querySelectorAll('label.ant-checkbox-wrapper, label')].find(l => (l.innerText || '').replace(/\\s+/g, ' ').trim() === {w}) || null)"""
                    if not await self._js(f"!!{lab}"):
                        raise FillError(f"{n}: no option exactly {str(want)[:50]!r}")
                    if await self._js(f"!!({lab}).querySelector('input:checked')"):
                        continue
                    await self._sleep(self.pacer.think())
                    await self._click_node(lab, f"{n} = {str(want)[:30]!r}", any_element=True)
                    await self._sleep(random.uniform(0.2, 0.4))
                    if not await self._js(f"!!({lab}).querySelector('input:checked')"):
                        raise FillError(f"{n}: {str(want)[:30]!r} did not take after the click")
                    self.log.append((n, "tick", str(want)[:60]))
                return
            box = f"{item}.querySelector('textarea, input[type=text], input[type=number]')"
            if await self._js(f"(e => !!e && (e.readOnly || e.disabled))({box})"):
                # the US disability form fills its own Name / Date boxes and locks them
                have = (await self._js(f"({box}).value") or "").strip()
                if have.lower() == str(one).strip().lower() or (have and n in (getattr(self, "meta", None) or {}).get("df_pos", {})
                                                                 and fld.label.startswith(("Your full name", "Today's date"))):
                    self.log.append((n, "prefilled", have[:40]))
                    return
                raise FillError(f"{n}: a locked box showing {have[:40]!r}, not {str(one)[:40]!r}")
            if fld.kind == "textarea" or await self._js(f"({box} || {{}}).tagName === 'TEXTAREA'"):
                await self._sleep(self.pacer.compose(len(str(one))))
            return await self.fill_text_expr(box, str(one), n)
        if n.startswith("pi."):
            self._typed[n] = str(one)
        await super().fill_field(fld, a)

    async def _settle_personal(self):
        """ANDREW + the résumé parse can land AFTER the personal boxes were typed (it put
        "KUMAR" in First Name and "ALEX" in Middle Name, over "Alex"). Before leaving the first step every
        personal text box is checked: a box the sheet typed shows exactly that; any other box is left empty."""
        if not await self._js(f"!!document.getElementById('{self.PI}firstName')"):
            return
        await self._sleep(1.0)
        boxes = json.loads(await self._js(f"""JSON.stringify([...document.querySelectorAll('input[id^="{self.PI}"]')]
            .filter(e => e.type === 'text' && !e.readOnly && !e.disabled && e.getClientRects().length).map(e => [e.id, e.value || '']))""") or "[]")
        for fid, val in boxes:
            n = "pi." + fid[len(self.PI):]
            if n[3:] in g.DF_SELECTS or n == "pi.mobilePhone" or "phone" in n.lower():
                continue
            want, el = self._typed.get(n), f"document.getElementById({json.dumps(fid)})"
            try:
                if want is None:
                    if val.strip():
                        await self._click_node(el, n)
                        await self._clear_focused()
                        self.log.append((n, "clear", f"résumé-parse text removed late ({val[:30]!r})"))
                elif val.strip().lower() != want.strip().lower():
                    await self.fill_text_expr(el, want, n)
                    self.log.append((n, "retype", f"the résumé parse had written {val[:30]!r}"))
            except FillError as e:            # the read-back still shows the box as it is: the check sees it
                self.log.append((n, "settle", f"not fixed: {e}"))

    async def _read_now(self, names):
        kinds = (getattr(self, "meta", None) or {}).get("df_kinds") or {}
        out = {}
        for n in names:
            el = self._el(n)
            k = kinds.get(n, "text")
            if n == "df.ack":
                out[n] = ["I agree to the Candidate Acknowledgement"] if await self._js(f"(e => !!e && e.checked)({el})") else []
            elif n == "df.resume":
                out[n] = await self._js("[...document.querySelectorAll('.ant-upload-list')].map(l => l.innerText).join(' ').trim()") or ""
            elif n.startswith("q.") and k == "multi":
                out[n] = json.loads(await self._js(f"""(it => JSON.stringify(it ? [...it.querySelectorAll('input[type=checkbox]:checked')]
                    .map(i => ((i.closest('label') || {{}}).innerText || '').replace(/\\s+/g, ' ').trim()) : null))({self._item_js(json.dumps(n))})"""))
            elif n.startswith("q.") and k == "radio":
                out[n] = await self._js(f"""(it => {{ if (!it) return null; const i = it.querySelector('input[type=radio]:checked');
                    return i ? (i.closest('label').innerText || '').replace(/\\s+/g, ' ').trim() : ''; }})({self._item_js(json.dumps(n))})""")
            elif k == "select" or (n.startswith("pi.") and n[3:] in g.DF_SELECTS):
                out[n] = await self._js(f"""(e => {{ if (!e) return null; const s = e.closest('.ant-select'); const i = s && s.querySelector('.ant-select-selection-item');
                    return i ? (i.getAttribute('title') || i.textContent || '').trim() : ''; }})({el})""")
            else:
                out[n] = await self._js(f"(e => e ? (e.value || '') : null)({el})")
        return out

    async def discover_fields(self, known):
        """Next step once this one is filled: snapshot it (its DOM is replaced), press "Next" (never Submit), let
        the orchestrator's late pass fill the step it shows. A step "Next" will not leave (a field it calls invalid)
        or an "already applied" notice ends the walk."""
        nxt = self.NEXT_JS
        if self._next_tries >= 6 or not await self._js(f"!!({nxt})"):
            return []
        if await self._js(f"{self._submit_rx()}.test((({nxt}).textContent || '').trim())"):
            raise FillError("the 'Next' control reads like the submit control — refusing to click it")
        await self._settle_personal()
        here = [n for n in await self.present_in_order(list(known)) if n in known]
        snap = await self._read_now(here)
        before = await self._js("location.href + '|' + [...document.querySelectorAll('.ant-form-item-label')].map(l => l.innerText).join('|').slice(0, 2000)")
        await self._sleep(self.pacer.review())
        self._next_tries += 1
        try:
            await self._click_node(nxt, "Next")
        except FillError:
            # something lies over it (an Ant dropdown left open, a toast): close it, look again ONCE
            cover = await self._js(f"""(b => {{ const r = b.getBoundingClientRect(); const h = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
                return h ? (h.tagName + '.' + (h.className || '') + ' ' + (h.textContent || '').trim().slice(0, 40)) : 'nothing'; }})({nxt})""")
            self.log.append(("<step>", "next", f"covered by {str(cover)[:120]}"))
            await self._accept_privacy()            # the privacy / SMS dialogs can open late; nothing else is dismissed blind
            await self._decline_sms()
            await self._js("document.activeElement && document.activeElement.blur && document.activeElement.blur()")
            await self._sleep(0.8)
            try:
                await self._click_node(nxt, "Next", block="center")
            except FillError as e:
                self.log.append(("<step>", "next", f"not pressed: {e}"))
                return []
        for _ in range(30):
            await self._sleep(0.5)
            if await self._js("location.href + '|' + [...document.querySelectorAll('.ant-form-item-label')].map(l => l.innerText).join('|').slice(0, 2000)") != before:
                break
        else:
            errs = await self._js("""JSON.stringify([...document.querySelectorAll('.ant-form-item-explain-error, .ant-alert-message, [role=alert]')]
                                     .filter(e => e.getClientRects().length).map(e => e.textContent.trim().slice(0, 90)).slice(0, 5))""")
            self.log.append(("<step>", "next", f"the step did not change: {errs}"))
            return []
        if self._next_tries == 1 and await self._js("""/you have already applied|already applied (for|to) this (job|position|posting)|cannot (re-?)?apply|not eligible to re-?apply/i
                                                       .test(document.body.innerText || '')"""):
            raise FillError("Dayforce says an application for this posting already exists")
        self._snap.update({k: v for k, v in snap.items() if v is not None})
        self.log.append(("<step>", "next", f"step {self._next_tries + 1} after reading back {len(snap)} fields"))
        self.advanced = True
        await self._sleep(self.pacer.page_read())
        return []

    async def read_fields(self, fields, files):
        names = [x.name for x in fields]
        here = set(await self.present_in_order(names))
        out = await self._read_now([n for n in names if n in here])
        for n in names:
            if n not in here:
                out[n] = self._snap.get(n)
        res = files.get("df.resume")
        if res is not None:
            out["df.resume"] = res if res in (out.get("df.resume") or "") else ""
        return out


class JobviteFiller(NativeFormFiller):
    """Jobvite (jobs.jobvite.com/<co>/job/<id>/apply), AngularJS. The apply URL first shows a DATA-CONSENT page
    ("Location of Residence"): the policy for a resident of India is chosen; a DEFAULT policy commits itself on
    selection (Jobvite's own script posts the consent form and the apply page loads), while a policy that shows
    its own Accept text is left to the candidate. The apply page is steps: 1 = résumé + applyFields, then EEO /
    OFCCP / pre-screen steps, each rendered only once "Next →" is pressed (ng-if: the previous step's DOM is
    destroyed, its values live on in the page's model). So each step is read back BEFORE Next and that
    snapshot stands in for the DOM read-back of the steps that are gone.
    The final control is a type=submit "Send Application" (its hidden "Sending Application" spinner text is part
    of its textContent); submitting runs invisible reCAPTCHA, and success navigates to a server-given page."""
    READY_JS = ("!!document.getElementById('jv-country-select') "
                "|| !!document.querySelector('form[name=\"scopeData.applyForm\"] [name^=\"input-\"]')")
    FORM_JS = "!!document.querySelector('form[name=\"scopeData.applyForm\"] [name^=\"input-\"]')"
    SUBMIT_RE = r"^\s*(send|submit)(\s+(my\s+|your\s+)?application)?(\s+sending\s+application)?\s*$"
    CONFIRM_URL_RE = r"confirmation|/thanks?\b|/thankyou|[?&]success\b|/applied\b"
    # the step-advance control: exactly "Next" (an arrow allowed) — never anything the submit pattern matches
    NEXT_JS = """[...document.querySelectorAll('button')].filter(b => b.getClientRects().length && !b.disabled
                   && /^\\s*next\\s*(→|->|>)?\\s*$/i.test(b.textContent || '') && b.type === 'button')[0] || null"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._snap = {}          # name -> read-back taken just before "Next" destroyed that step's DOM
        self._kinds = {}         # name -> Field.kind of every field the filler touched
        self._next_tries = 0

    def form_url(self, meta, url):
        return f"https://jobs.jobvite.com/{meta['token']}/job/{meta['job_id']}/apply"

    # the résumé "Select" button; its file input lives in a dropdown Jobvite appends to <body> (one per attachment
    # button: résumé AND cover letter), so the right input is the one in the dropdown that button opened
    RESUME_BTN_JS = "document.querySelector('#attachResume button[jv-add-attachment]')"
    RESUME_INPUT_JS = """([...document.querySelectorAll('.jv-add-attachment')].filter(d => d.getClientRects().length)
                          .map(d => d.querySelector('input[type=file]')).filter(Boolean)[0] || null)"""

    def _el_js(self, n):
        return (f"""(n => n === 'jv.resume' ? {self.RESUME_BTN_JS}
                   : document.getElementById('jv-field-' + n)
                     || [...document.querySelectorAll('[name="' + CSS.escape(n) + '"],[name="' + CSS.escape('input-' + n) + '"]')]
                          .find(e => e.type !== 'hidden') || null)({n})""")

    async def open(self, url):
        await super().open(url)
        if await self._js("!!document.getElementById('jv-country-select')"):
            await self._consent()
        await WorkableFiller._decline_cookies(self)

    async def _consent(self):
        """Choose the residence policy that covers India and commit it. A DEFAULT policy commits itself on
        selection (Jobvite posts it); a policy shown with "I Accept" is accepted — the candidate's decision ("yes
        accept"), the same as ticking a GDPR box. The submit guard swallows EVERY form submission, so its window
        is opened for that one click only, and only for the consent form's own Accept button (never "I Decline",
        never anything on the application form)."""
        opts = json.loads(await self._js("""JSON.stringify([...document.getElementById('jv-country-select').options]
                                            .filter(o => o.value).map(o => o.text.trim()))"""))
        pick = (next((o for o in opts if re.search(r"\bindia\b", o, re.I)), None)
                or next((o for o in opts if re.fullmatch(r"other|rest of (the )?world|all other( countries| locations)?|global", o, re.I)), None)
                or (opts[0] if len(opts) == 1 else None))
        if not pick:
            raise FillError(f"Jobvite consent: no residence option for India among {opts[:8]}")
        await NativeFormFiller.fill_native_select_expr(self, "document.getElementById('jv-country-select')", pick,
                                                       "consent: location of residence")
        accept = """[...document.querySelectorAll('form[name="consentForm"] button[type=submit]')]
                      .filter(b => b.getClientRects().length && /^\\s*(i\\s+)?(accept|agree)\\s*$/i.test(b.textContent || ''))[0] || null"""
        how = "default data-consent policy, committed by Jobvite"
        clicked = False
        for _ in range(40):          # a default policy auto-commits; an explicit one shows "I Accept"
            await self._sleep(0.5)
            try:
                if await self._js(self.FORM_JS):
                    break
                if not clicked and await self._js(f"!!({accept})"):
                    await self._sleep(self.pacer.page_read())          # a person reads the notice first
                    if await self._js(self.FORM_JS):
                        break
                    await self._js("window.__fpAllow = 1")             # this one consent click only
                    await self._click_node(accept, "consent: I Accept")
                    clicked, how = True, "privacy notice accepted (I Accept) — the candidate's standing decision"
            except FillError as e:
                if "consent: I Accept" in str(e):
                    raise
            finally:
                if clicked:
                    try:
                        await self._js("window.__fpAllow = 0")         # closed whatever happens (no-op once it navigated)
                    except FillError:
                        pass
        else:
            raise FillError("Jobvite: the apply form did not load after the consent step")
        self.log.append(("<consent>", "residence", f"{pick} ({how})"))
        await self._sleep(1.0)
        await self._install_guard()                   # a NEW document: the guard must be put back
        await self._sleep(self.pacer.page_read())

    async def present_in_order(self, names):
        """Only fields rendered on the CURRENT step, in order; Country before State (its list may depend on it)."""
        order = json.loads(await self._js(f"""JSON.stringify({json.dumps(names)}
            .map(n => [n, {self._el_js('n')}])
            .filter(p => p[1] && (p[1].type === 'file' || p[1].getClientRects().length
                                  || ((p[1].labels && p[1].labels[0]) || p[1].closest('label') || {{getClientRects: () => []}}).getClientRects().length))
            .sort((a, b) => a[1].compareDocumentPosition(b[1]) & 2 ? 1 : -1).map(p => p[0]))"""))
        return order

    async def fill_field(self, fld, a):
        self._kinds[fld.name] = fld.kind
        if fld.kind == "file":
            await self.upload_resume(a.value)
            return
        await super().fill_field(fld, a)

    async def upload_resume(self, path):
        """Like a person: "Select" opens the résumé's attachment menu; the file goes onto THAT menu's input (never
        the cover letter's). Done when the résumé's own file list shows the name. Jobvite then PARSES it and
        prefills EMPTY fields — the résumé comes first in the form, so typed values land after the prefill."""
        path = os.path.abspath(path)
        if not os.path.exists(path):
            raise FillError(f"file missing: {path}")
        base = os.path.basename(path)
        await self._sleep(self.pacer.upload())
        await self._click_node(self.RESUME_BTN_JS, "résumé: Select")
        for _ in range(10):
            await self._sleep(0.3)
            if await self._js(f"!!{self.RESUME_INPUT_JS}"):
                break
        else:
            raise FillError("résumé: the attachment menu did not open")
        r = await self._send("Runtime.evaluate", {"expression": self.RESUME_INPUT_JS, "returnByValue": False})
        oid = r.get("result", {}).get("objectId")
        if not oid:
            raise FillError("résumé: file input not found in its menu")
        await self._send("DOM.setFileInputFiles", {"files": [path], "objectId": oid})
        for _ in range(60):
            await self._sleep(0.5)
            got = await self._js("(document.querySelector('#attachResume .jv-file-list') || {}).innerText || ''")
            if base in (got or ""):
                break
            err = await self._js("(document.querySelector('#attachResume .jv-error') || {}).innerText || ''")
            if err:
                raise FillError(f"résumé upload refused: {err[:100]}")
        else:
            raise FillError(f"résumé: {base!r} never showed in the résumé's file list")
        self._snap["jv.resume"] = got                                    # its step's DOM goes away on "Next"
        if await self._js(f"!!{self.RESUME_INPUT_JS}"):                 # close the menu if it stayed open
            await self._key("Escape", "Escape", 27)
        await self._sleep(2.0)                                          # let the parse-prefill land
        self.log.append(("jv.resume", "upload", base))

    async def discover_fields(self, known):
        """Advance to the next step once the current one is filled: snapshot this step's read-back, press
        "Next →" (never the submit control), and let the orchestrator's late pass fill the step it reveals."""
        nxt = self.NEXT_JS
        if self._next_tries >= 4 or not await self._js(f"!!({nxt})"):
            return []
        if await self._js(f"{self._submit_rx()}.test((({nxt}).textContent || '').trim())"):
            raise FillError("the 'Next' control reads like the submit control — refusing to click it")
        self._next_tries += 1
        here = [n for n in await self.present_in_order(list(self._kinds)) if n in self._kinds]
        snap = await NativeFormFiller.read_fields(self, [g.Field(n, n, "", False, [], "", kind=self._kinds[n]) for n in here
                                                         if n != "jv.resume"], {})
        if await self._js("!!document.querySelector('#attachResume .jv-file-list')"):
            snap["jv.resume"] = await self._js("document.querySelector('#attachResume .jv-file-list').innerText || ''")
        before = await self._js("JSON.stringify([...document.querySelectorAll('[name^=\"input-\"]')].map(e => e.name))")
        await self._sleep(self.pacer.review())
        await self._click_node(nxt, "Next →")
        for _ in range(20):
            await self._sleep(0.4)
            if await self._js("JSON.stringify([...document.querySelectorAll('[name^=\"input-\"]')].map(e => e.name))") != before:
                break
        else:
            self.log.append(("<step>", "next", "the step did not change — the page kept it (a field it calls invalid)"))
            return []
        self._snap.update({k: v for k, v in snap.items() if v is not None})
        self.log.append(("<step>", "next", f"step {self._next_tries + 1} after reading back {len(snap)} fields"))
        await self._sleep(self.pacer.page_read())
        return []

    async def read_fields(self, fields, files):
        out = await super().read_fields([x for x in fields if x.name != "jv.resume"], files)
        if await self._js("!!document.querySelector('#attachResume .jv-file-list')"):      # still on step 1
            self._snap["jv.resume"] = await self._js("document.querySelector('#attachResume .jv-file-list').innerText || ''")
        res = files.get("jv.resume")
        out["jv.resume"] = res if res and res in (self._snap.get("jv.resume") or "") else ""
        # a step that "Next" destroyed: its controls are gone from the DOM (a radio group then reads as '' rather
        # than null), so its values are the read-back taken just before "Next" — never a guess
        gone = set(self._snap) - set(await self.present_in_order(list(self._snap)))
        for n in gone - {"jv.resume"}:
            out[n] = self._snap[n]
        return out


class WorkableViewFiller(WorkableFiller):
    """A Workable job-BOARD page (jobs.workable.com/view/<id>): the same Workable form, opened inline by the page's
    "Apply now" button. That button is clicked once, inside the submit guard's one-shot window (its text matches
    no submit pattern today, but the window makes sure the guard never counts it)."""
    READY_JS = ("!!document.getElementById('email') || [...document.querySelectorAll('button')]"
                ".some(b => b.getClientRects().length && /^\\s*apply( now)?\\s*$/i.test(b.textContent || ''))")

    def form_url(self, meta, url):
        return meta.get("url") or url

    async def _key(self, key, code, vk):
        """Escape would close the dialog the whole form lives in: blur the field instead (an address autocomplete or a
        date picker closes on blur), every other key as usual."""
        if key == "Escape":
            await self._js("(() => { const a = document.activeElement; if (a && a !== document.body) a.blur();"
                           " return true; })()")
            return
        await super()._key(key, code, vk)

    async def open(self, url):
        await GreenhouseFiller.open(self, url)
        await self._decline_cookies()
        if not await self._js("!!document.getElementById('email')"):
            await self._js("window.__fpAllow = 1")
            try:
                await self._click_node("[...document.querySelectorAll('button')].find(b => b.getClientRects().length"
                                       " && /^\\s*apply( now)?\\s*$/i.test(b.textContent || ''))", "open the form: Apply now")
            finally:
                await self._js("window.__fpAllow = 0")
            for _ in range(40):
                await self._sleep(0.5)
                if await self._js("!!document.getElementById('email')"):
                    break
            else:
                raise FillError("form never rendered (the job board's Apply now opened no form)")
            await self._sleep(self.pacer.page_read())


class SmartRecruitersFiller(NativeFormFiller):
    """SmartRecruiters' apply page (jobs.smartrecruiters.com/oneclick-ui/company/<Company>/publication/<uuid>): an
    Angular app built from web components (spl-input, spl-autocomplete, spl-phone-field, spl-dropzone, spl-radio,
    spl-checkbox) whose real <input>s sit inside SHADOW roots: document.querySelector, document.activeElement and
    document.elementFromPoint all stop at a component's host. Every lookup here goes through window.__sr (deep
    query, deep focus, deep hit test). Page 1: personal information (name, e-mail and its confirmation, the city
    PICKED from the place suggestions, phone with its own country picker, LinkedIn / website, résumé), then "Next"
    (it only validates and moves to the /screening route). Page 2: the company's screening questions (text,
    textarea, single / multi select, radios, a "Confirmed" box), questions shown only for some answers, and the
    privacy-notice consent boxes; then "Submit". The form is read from the page's own context (__OC_CONTEXT__ and
    its /config): question ids, types, options and which answers reveal which questions. After Submit
    SmartRecruiters may e-mail an authentication code; success is the /success route."""
    READY_JS = "!!window.__OC_CONTEXT__ && !!__sr.inner(__sr.one('oc-input[data-test=personal-info-first-name-input]'))"
    CONFIRM_URL_RE = r"/publication/[^/?#]+/success\b"
    SR_JS = r"""(window.__sr || (window.__sr = (() => { const S = {};
      S.all = (sel, root) => { if (root === null) return []; const out = [], start = root || document;
        const walk = r => { r.querySelectorAll(sel).forEach(e => out.push(e)); r.querySelectorAll('*').forEach(e => e.shadowRoot && walk(e.shadowRoot)); };
        walk(start); if (start.shadowRoot) walk(start.shadowRoot); return out; };
      S.one = (sel, root) => S.all(sel, root)[0] || null;
      S.inner = (h, sel) => { if (!h) return null; sel = sel || 'input:not([type=hidden]),textarea'; return S.one(sel, h); };
      S.active = () => { let a = document.activeElement; while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement; return a; };
      S.hit = (x, y) => { let h = document.elementFromPoint(x, y);
        for (let k = 0; h && h.shadowRoot && k < 20; k++) { const d = h.shadowRoot.elementFromPoint(x, y); if (!d || d === h) break; h = d; } return h; };
      // the RENDERED ancestry: slotted content (an option's text, a button's label) belongs to the component it is
      // slotted into, so a node's assigned slot comes before its DOM parent
      S.within = (outer, n) => { for (let k = 0; n && k < 300; n = n.assignedSlot || n.parentNode || n.host, k++) if (n === outer) return true; return false; };
      S.vis = e => !!e && e.getClientRects().length > 0;
      S.norm = s => String(s || '').replace(/\s+/g, ' ').trim();
      S.text = root => { let t = ''; const walk = n => { if (n.nodeType === 1 && /^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE)$/.test(n.tagName)) return;
        if (n.nodeType === 3) t += n.textContent + ' '; if (n.shadowRoot) walk(n.shadowRoot); n.childNodes.forEach(walk); };
        if (root) walk(root); return t.replace(/\s+/g, ' '); };
      S.q = id => { const f = S.one('sr-screening-questions-form'); if (!f) return null;
        return S.all('[data-test=question-container] > *', f).find(e => e.question && e.question.id === id) || null; };
      S.label = (q, id) => { const d = (q && q.question) || {}; const fs = (d.fields || d.questionsFields || [])[0] || {};
        const v = (fs.values || fs.questionsFieldValues || []).find(o => String(o.id) === String(id) || String(o.fieldValue) === String(id));
        return v ? S.norm(v.label) : null; };
      S.opts = root => S.all('[role=option]', root).filter(S.vis).map(o => { const h = o.getRootNode().host || o; return {o, h, t: S.norm(h.textContent)}; });
      return S; })()))"""
    PI = {"sr.firstName": "oc-input[data-test=personal-info-first-name-input]",
          "sr.lastName": "oc-input[data-test=personal-info-last-name-input]",
          "sr.email": "oc-input[data-test=personal-info-email-input]",
          "sr.city": "spl-autocomplete[data-test=location-autocomplete]",
          "sr.phone": "spl-phone-field",
          "sr.linkedin": "oc-input[data-test=web-profiles-linkedin]",
          "sr.website": "oc-input[data-test=web-profiles-website]",
          "sr.resume": "spl-dropzone[data-test=resume-upload]",
          "sr.message": "oc-textarea[data-test=hiring-manager-message-text]",
          # the work-history / education ENTRY editors (LinkedIn, SAP require them)
          "sr.experience": "div[data-test=experience]",
          "sr.education": "div[data-test=education]"}
    CONFIRM_EMAIL = "__sr.inner(__sr.one('oc-input[data-test=personal-info-email-confirm-input]'))"
    NEXT_BTN = "(h => h ? __sr.one('spl-button', h) : null)(__sr.one('oc-button[data-test=footer-next]'))"
    SUBMIT_BTN = "(h => h ? __sr.one('spl-button', h) : null)(__sr.one('oc-button[data-test=footer-submit]'))"
    _IN_TEXTAREA = "(a => !!a && a.tagName === 'TEXTAREA')(__sr.active())"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._snap, self._qtype, self._cond, self._consent, self._fields, self._qid = {}, {}, {}, {}, {}, {}
        self._paged, self._resume_base = False, None
        self._entries_done = {}     # sr.experience / sr.education -> the line whose entry was saved

    def form_url(self, meta, url):
        return meta["url"]

    async def _js(self, expr):
        return await super()._js(f"{self.SR_JS};\n{expr}")

    # ---------------------------------------------------------------- where each field lives
    def _host(self, name):
        if name in self.PI:
            return f"__sr.one({json.dumps(self.PI[name])})"
        if name in self._qid:
            return f"__sr.q({json.dumps(self._qid[name])})"
        if name == "gdpr_sr_no_policy":
            return "__sr.one('spl-checkbox#noPolicy')"
        if name in self._consent:
            lab, i = self._consent[name]
            return f"""((L, i) => {{ const bs = __sr.all('spl-checkbox[data-test=consent-box]');
                return bs.find(b => __sr.norm(b.textContent).replace(/\\s+/g, '') === L) || bs[i] || null; }})({json.dumps(lab)}, {i})"""
        return "null"

    def _input(self, name):
        h = self._host(name)
        if name == "sr.phone":
            return f"__sr.inner({h}, 'input[type=tel]')"
        if name == "sr.resume":
            return f"__sr.inner({h}, 'input[type=file]')"
        if name in self._consent or self._qtype.get(name) == "checkbox":
            return f"__sr.inner({h}, 'input[type=checkbox]')"
        return f"__sr.inner({h})"

    def _el(self, name):
        return f"({self._input(name)})"

    async def present_in_order(self, names):
        pairs = ",".join(f"[{json.dumps(n)}, () => {self._host(n)}]" for n in names)
        got = json.loads(await self._js(f"""JSON.stringify([{pairs}].map(p => {{ let e = null; try {{ e = p[1](); }} catch (x) {{}}
            return [p[0], e]; }}).filter(p => p[1] && __sr.vis(p[1]))
            .map(p => [p[0], p[1].getBoundingClientRect().top + window.scrollY]).sort((a, b) => a[1] - b[1]).map(p => p[0]))"""))
        # the résumé first: anything the site reads from it lands before the sheet's answers are typed
        return (["sr.resume"] if "sr.resume" in got else []) + [n for n in got if n != "sr.resume"]

    # ---------------------------------------------------------------- the form, from the page's own context
    async def schema_from_dom(self):
        ctx = json.loads(await self._js("""(async () => { const c = window.__OC_CONTEXT__ || {}; let conf = null;
            try { const r = await fetch('/oneclick-ui/api/company/' + encodeURIComponent((c.company || {}).id) + '/publication/'
                                        + encodeURIComponent(c.publicationUuid) + '/config', {credentials: 'include'});
                  if (r.ok) conf = await r.json(); } catch (e) {}
            const sc = c.screeningConfiguration || {};
            const PI = PI_MAP;
            const msg = __sr.one('spl-textarea', __sr.one(PI['sr.message']));
            return JSON.stringify({features: c.features || {}, consent: (c.consent || {}).consentScopeConfigs || [],
              noPolicy: !!((c.consent || {}).noPolicyDescription) && !(c.consent || {}).privacyPolicyUrl,
              noPolicyText: (c.consent || {}).noPolicyDescription || '',
              questions: sc.questions || [], cond: sc.conditionalConfigurations || [], fs: (conf || {}).fieldSets || null,
              present: Object.fromEntries(Object.entries(PI).map(([k, s]) => [k, !!__sr.one(s)])),
              msgLabel: msg ? msg.getAttribute('label') : null}); })()""".replace("PI_MAP", json.dumps(self.PI))))
        fs, feat, present = ctx.get("fs") or {}, ctx.get("features") or {}, ctx.get("present") or {}
        out = []

        def add(name, label, typ, required, options=(), section="question", desc="", kind=""):
            f_ = g.Field(name=name, label=label, type=typ, required=bool(required), options=list(options),
                         section=section, description=desc, kind=kind)
            out.append(f_)
            self._fields[name] = f_

        def req(key, feat_key=None, default=False):
            v = (fs.get(key) or {}).get("required") if fs else None
            if v is None and feat_key:
                v = feat.get(feat_key)
            return bool(default if v is None else v)

        social = fs.get("socialProfiles") or {}
        if present.get("sr.firstName"):
            add("sr.firstName", "First name", "input_text", True, kind="text")
        if present.get("sr.lastName"):
            add("sr.lastName", "Last name", "input_text", True, kind="text")
        if present.get("sr.email"):
            add("sr.email", "Email", "input_text", True, desc="typed twice: into Email and into 'Confirm your email'", kind="email")
        if present.get("sr.city"):
            add("sr.city", "City", "input_text", req("placeOfResidence", "locationRequired", True),
                desc="place of residence, picked from the site's city suggestions", kind="location")
        if present.get("sr.phone"):
            add("sr.phone", "Phone number", "input_text", req("phoneNumber", "phoneNumberRequired"), kind="phone")
        if present.get("sr.linkedin"):
            add("sr.linkedin", "LinkedIn", "input_text", (social.get("linkedIn") or {}).get("required"), kind="url")
        if present.get("sr.website"):
            add("sr.website", "Website", "input_text", (social.get("website") or {}).get("required"), kind="url")
        if present.get("sr.resume"):
            add("sr.resume", "Resume", "input_file", req("resume", "resumeRequired", True), kind="file")
        if present.get("sr.message") and req("messageToHiringManager"):
            add("sr.message", ctx.get("msgLabel") or "Message to the hiring manager", "textarea", True, kind="textarea")
        for key, lab, fk in (("experience", "Experience (work-history entries on the form)", "experienceRequired"),
                             ("education", "Education (entries on the form)", "educationRequired")):
            # a REQUIRED entry section is filled from the candidate's profile (one entry: the candidate's current job / the candidate's degree,
            # see _sr_entry); one the page does not show is still a hold. Optional sections stay empty.
            if req(key, fk):
                add(f"sr.{key}", lab, "input_text", True, kind="entries" if present.get(f"sr.{key}") else "unknown",
                    desc="one entry typed from the profile")

        def opts_of(q):
            fx = (q.get("fields") or q.get("questionsFields") or [{}])[0] or {}
            return fx, [(str(v.get("id")), re.sub(r"\s+", " ", str(v.get("label") or "")).strip())
                        for v in (fx.get("values") or fx.get("questionsFieldValues") or []) if v.get("label")]
        qs = {q.get("id"): q for q in ctx.get("questions") or []}
        shown_when = {}
        for c in ctx.get("cond") or []:
            for cq in c.get("conditionalQuestionIds") or []:
                shown_when.setdefault(cq, []).append((c.get("questionId"), [str(x) for x in c.get("fieldValues") or []]))
        for q in ctx.get("questions") or []:
            t, qid = q.get("type"), q.get("id")
            if t == "info" or not qid:
                continue
            fx, opts = opts_of(q)
            lab = g._plain(q.get("label") or "") or t
            need = bool(q.get("required") or fx.get("required"))
            sec = "eeo" if q.get("diversity") else "question"
            desc = ""
            if qid in shown_when:      # appears only for some answers: required only once it is shown (after_fill)
                why = []
                for tq, vals in shown_when[qid]:
                    names = dict(opts_of(qs.get(tq) or {})[1])
                    why.append(f"{g._plain((qs.get(tq) or {}).get('label') or '')[:90]!r} is answered "
                               + " / ".join(repr(names.get(v, v)) for v in vals))
                desc = "Shown only when " + "; or ".join(why) + "."
                self._cond[qid], need = need, False
            name = f"sq.{qid}"
            if t == "checkbox" and re.search(r"\bconsent\b|personal data|privacy|marketing|newsletter|business updates|"
                                             r"talent (pool|community)|future (career |job )?(opportunit|roles|positions)", lab, re.I):
                name = f"gdpr_sq_{qid}"   # a data / marketing consent box: the consent rule ticks it only if REQUIRED
            self._qid[name] = qid
            self._qtype[name] = t
            labels = [o[1] for o in opts]
            if t == "text":
                add(name, lab, "input_text", need, (), sec, desc, "text")
            elif t == "textarea":
                add(name, lab, "textarea", need, (), sec, desc, "textarea")
            elif t == "select" and fx.get("multipleChoice"):
                add(name, lab, "multi_value_multi_select", need, labels, sec, desc, "multi")
            elif t == "select":
                add(name, lab, "multi_value_single_select", need, labels, sec, desc, "select")
            elif t == "radio":
                add(name, lab, "multi_value_single_select", need, labels, sec, desc, "radio")
            elif t == "checkbox":      # one box; its one value reads "Confirmed"
                add(name, lab, "multi_value_multi_select", need, labels[:1] or ["Confirmed"], sec, desc, "multi")
            elif t == "currency":      # a number box (spl-number-field, units = metadata.currency)
                cur = str((q.get("metadata") or {}).get("currency") or "").upper()
                add(name, f"{lab} (a number, in {cur})" if cur and cur.lower() not in lab.lower() else lab,
                    "input_text", need, (), sec, desc, "number")
            elif need or qid in self._cond and self._cond[qid]:
                add(name, lab, "input_text", need, (), sec, desc, "unknown")   # languages, or a type not seen yet
        boxes = [c for c in ctx.get("consent") or [] if c.get("checkboxRequired")]
        for i, c in enumerate(boxes):
            raw = str(c.get("label") or "")
            lab = re.sub(r"\s+", " ", raw.replace("[WHATS_APP_LOGO]", "WhatsApp")).strip()
            name = f"gdpr_sr_{re.sub(r'[^a-z0-9]+', '_', str(c.get('scope') or 'consent').lower())}_{i}"
            self._consent[name] = (re.sub(r"\s+", "", raw.replace("[WHATS_APP_LOGO]", "")), i)
            add(name, lab, "multi_value_multi_select", c.get("required"), [lab], "question", "", "multi")
        # a company with no privacy policy set gets SmartRecruiters' own notice ("your application will
        # trigger some processing of your personal data...") with a REQUIRED box (spl-checkbox#noPolicy) on the
        # screening page. It is not in consentScopeConfigs: the box stayed empty and Submit bounced ("Please fill in
        # this field."). It is the required data-processing acknowledgement for this application: the consent rule ticks it.
        if ctx.get("noPolicy") and not boxes and (feat.get("askForConsent") is not False):
            lab = re.sub(r"\s+", " ", ctx.get("noPolicyText") or "").strip() or "Personal data processing notice"
            self._consent["gdpr_sr_no_policy"] = ("", -1)
            add("gdpr_sr_no_policy", lab, "multi_value_multi_select", True, [lab], "question", "", "multi")
        self.log.append(("<form>", "schema", f"{len(out)} fields ({len(self._qid)} questions, "
                                             f"{len(self._cond)} conditional, {len(self._consent)} consent boxes)"))
        return out

    # ---------------------------------------------------------------- shadow-DOM-aware primitives
    async def _click_deep(self, expr, what, within=None, block="center"):
        """Click a control inside shadow roots. Same guards as _click_node: it must be visible, and the random click
        point must land on it (or inside `within`, its component) — never on a link. An option of an open list is
        clicked with block='nearest': scrolling the page closes SmartRecruiters' suggestion lists."""
        within = within or expr
        ok = await self._js(f"""(e => {{ if (!e) return 'missing'; if (!__sr.vis(e)) return 'not visible';
            e.scrollIntoView({{block: {json.dumps(block)}, behavior: 'instant'}}); return 'ok'; }})({expr})""")
        if ok != "ok":
            raise FillError(f"{what}: {ok} — refusing to click")
        await self._sleep(random.uniform(0.25, 0.45))
        r = await self._js(f"""(e => {{ if (!e) return null; const b = e.getBoundingClientRect();
            return (b.width && b.height) ? {{x: b.left, y: b.top, w: b.width, h: b.height}} : null; }})({expr})""")
        if not r:
            raise FillError(f"{what}: not visible")
        x = r["x"] + min(r["w"], 160) * random.uniform(0.3, 0.7)
        y = r["y"] + r["h"] * random.uniform(0.35, 0.65)
        hit = await self._js(f"""((e, w) => {{ const h = __sr.hit({x}, {y});
            return !!e && !!w && !!h && __sr.within(w, h) && !(h.closest && h.closest('a[href]')); }})({expr}, {within})""")
        if not hit:
            raise FillError(f"{what}: click point would hit a different element (or a link) — refused")
        await self._click_xy(x, y)

    async def _clear_focused(self):
        await self._send("Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": "a", "code": "KeyA",
                                                    "windowsVirtualKeyCode": 65, "modifiers": 4, "commands": ["selectAll"]})
        await self._send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA",
                                                    "windowsVirtualKeyCode": 65, "modifiers": 4})
        await self._key("Backspace", "Backspace", 8)
        left = "(e => !!e && 'value' in e ? String(e.value || '').length : 0)(__sr.active())"
        if await self._js(left):
            await self._js("(e => { if (e && e.select) e.select(); })(__sr.active())")
            await self._key("Backspace", "Backspace", 8)
            if await self._js(left):
                raise FillError("could not clear the field — refusing to type into leftover text")

    async def _verify_typed(self, expr, text, what):
        for attempt in range(2):
            got = await self._js(f"({expr}).value")
            if _same_typed(text, got) or (re.fullmatch(r"[\d\s()+-]{7,}", text or "") and _digits(text)
                                          and _digits(got).endswith(_digits(text))):
                return
            if attempt == 0:
                self.log.append((what, "retype", f"value did not stick ({str(got)[:40]!r})"))
                await self._sleep(random.uniform(0.6, 1.2))
                if await self._js(f"__sr.active() !== ({expr})"):
                    raise FillError(f"{what}: lost focus — refusing to retype blind")
                await self._clear_focused()
                await self._type(text)
        raise FillError(f"{what}: value did not stick after a retype ({str(got)[:50]!r})")

    async def _type_into(self, expr, value, what):
        text = str(value)
        if not await self._js(f"(e => !!e && e.tagName === 'TEXTAREA')({expr})"):
            text = re.sub(r"\s*[\r\n]+\s*", " ", text).strip()          # Enter in an <input> submits a form
        text = await self._fit_maxlength(expr, text, what)
        await self._click_deep(expr, what)
        if not await self._js(f"__sr.active() === ({expr})"):
            raise FillError(f"{what}: did not take focus after click — refusing to type blind")
        if await self._js(f"String(({expr}).value || '').length > 0"):
            await self._clear_focused()
        await self._type(text)
        await self._verify_typed(expr, text, what)
        self.log.append((what, "type", f"{len(text)} chars"))

    async def _install_guard(self):
        """The submit guard, shadow-aware: the Submit control is an <spl-button> whose <button> sits in a shadow root
        and whose text is slotted, so the click's composedPath is checked, not e.target.closest('button'). Forms
        inside shadow roots get their own capture listener (a 'submit' event does not cross a shadow boundary).
        Installed again after "Next" (new components); the blocked-submit count is never reset."""
        await self._js("""(() => { if (window.__fillOnlySubmits === undefined) window.__fillOnlySubmits = 0;
          if (window.__fpAllow === undefined) window.__fpAllow = 0;
          const RX = SUBMIT_RX;
          const isSubmit = e => (e.composedPath ? e.composedPath() : [e.target]).slice(0, 14).some(n => n && n.tagName
              && /^(BUTTON|SPL-BUTTON|OC-BUTTON|INPUT)$/.test(n.tagName) && RX.test(__sr.norm(n.textContent || n.value || '')));
          const block = e => { e.preventDefault(); e.stopImmediatePropagation(); window.__fillOnlySubmits++; };
          if (!window.__srGuard) { window.__srGuard = 1;
            document.addEventListener('click', e => { if (window.__fpAllow > 0 || !isSubmit(e)) return; block(e); }, true);
            document.addEventListener('keydown', e => { if (e.key !== 'Enter' && e.key !== ' ') return;
              if (window.__fpAllow > 0 || !isSubmit(e)) return; block(e); }, true);
            document.addEventListener('submit', e => { if (window.__fpAllow > 0) return; block(e); }, true); }
          for (const f of __sr.all('form')) if (!f.__srGuard) { f.__srGuard = 1;
            f.addEventListener('submit', e => { if (window.__fpAllow > 0) return; block(e); }, true); }
          return true; })()""".replace("SUBMIT_RX", self._submit_rx()))

    async def open(self, url):
        try:
            await super().open(url)
        except FillError as e:
            # after ~6 test visits in 40 minutes the live worker got DataDome's CAPTCHA page on 34
            # SmartRecruiters postings in a row (each waited 30 s and counted toward parking the posting)
            if "never rendered" in str(e) and await self._js(
                    "!!document.querySelector('iframe[src*=\"captcha-delivery\"], iframe[src*=\"datadome\"]')"):
                raise BotWall("SmartRecruiters showed its bot wall (DataDome CAPTCHA) instead of the form — never solved")
            raise
        # a cookie banner over the form: the privacy-preserving choice (reject the optional cookies), if offered
        rej = "(e => e && __sr.vis(e) ? e : null)(document.getElementById('onetrust-reject-all-handler'))"
        if await self._js(f"!!{rej}"):
            try:
                await self._click_deep(rej, "cookie banner: reject optional cookies")
                await self._sleep(random.uniform(0.6, 1.0))
                self.log.append(("<page>", "cookies", "optional cookies rejected"))
            except FillError as e:
                self.log.append(("<page>", "cookies", str(e)[:100]))
        if await self._js("""/you have already applied|already applied (for|to) this/i.test(__sr.text(document.body))"""):
            raise FillError("SmartRecruiters says an application for this posting already exists")

    # ---------------------------------------------------------------- filling
    async def fill_field(self, fld, a):
        v = a.value
        one = v[0] if isinstance(v, list) else v
        n, k = fld.name, fld.kind
        if n == "sr.resume":
            return await self._upload(n, str(one))
        if n == "sr.city":
            return await self._pick_place(n, str(one))
        if n == "sr.phone":
            return await self._phone(n, str(one))
        if n in ("sr.experience", "sr.education"):
            return await self._sr_entry(n, str(one))
        if n == "sr.email":
            await self._type_into(self._input(n), one, n)
            await self._sleep(self.pacer.between_fields())
            return await self._type_into(self.CONFIRM_EMAIL, one, "sr.email (confirm)")
        if n in self._consent or self._qtype.get(n) == "checkbox":
            return await self._tick(n, any(x for x in (v if isinstance(v, list) else [v])))
        if k == "radio":
            return await self._pick_radio(n, str(one))
        if k in ("select", "multi"):
            return await self._pick_options(n, v if isinstance(v, list) else [v], multi=(k == "multi"))
        if k in ("text", "email", "url", "number", "textarea"):
            if k == "textarea":
                await self._sleep(self.pacer.compose(len(str(v))))
            return await self._type_into(self._input(n), v, n)
        raise FillError(f"{n}: field kind {k!r} is not supported by the filler")

    async def _upload(self, n, path):
        path = os.path.abspath(path)
        if not os.path.exists(path):
            raise FillError(f"file missing: {path}")
        await self._sleep(self.pacer.upload())
        r = await self._send("Runtime.evaluate", {"expression": f"{self.SR_JS};\n{self._input(n)}", "returnByValue": False})
        oid = r.get("result", {}).get("objectId")
        if not oid:
            raise FillError(f"{n}: file input not found")
        await self._send("DOM.setFileInputFiles", {"files": [path], "objectId": oid})
        base = os.path.basename(path)
        for _ in range(40):
            await self._sleep(0.5)
            t = await self._js(f"__sr.text({self._host(n)})") or ""
            if base in t:
                self._resume_base = base
                self.log.append((n, "upload", base))
                return
            if re.search(r"cannot be empty|bigger than|not supported|failed", t, re.I):
                raise FillError(f"{n}: the site refused the file: {t.strip()[:120]!r}")
        raise FillError(f"{n}: upload did not show {base!r}")

    async def _pick_place(self, n, target):
        """The city box is an autocomplete over SmartRecruiters' place list: typed text alone is not a value. Type the
        city, then click the suggestion reading EXACTLY the target ('Hyderabad, Telangana, India' — the list also
        offers 'Hyderābād, Sindh, Pakistan'); never the first one."""
        host, inp = self._host(n), self._input(n)
        want = re.sub(r"\s+", " ", target).strip()
        picked = f"(h => h && h.value && typeof h.value === 'object' ? __sr.norm(h.value.displayString || h.value.text) : '')({host})"
        if await self._js(picked) == want:
            return
        await self._sleep(self.pacer.think())
        await self._click_deep(inp, n)
        if not await self._js(f"__sr.active() === ({inp})"):
            raise FillError(f"{n}: did not take focus")
        if await self._js(f"String(({inp}).value || '').length > 0"):
            await self._clear_focused()
        await self._type(want.split(",")[0].strip())
        opts = f"(h => {{ const o = __sr.opts(h); return o.length ? o : __sr.opts(); }})({host})"
        seen = []
        for _ in range(20):
            await self._sleep(0.4)
            seen = json.loads(await self._js(f"JSON.stringify({opts}.map(o => o.t))"))
            if want in seen:
                break
        else:
            await self._key("Escape", "Escape", 27)
            raise FillError(f"{n}: {want!r} not among suggestions {seen[:5]} — refusing to guess")
        await self._sleep(random.uniform(0.3, 0.8))                       # a person reads the list first
        await self._click_deep(f"(({opts}).find(o => o.t === {json.dumps(want)}) || {{}}).h || null", f"{n} option {want!r}",
                               block="nearest")
        for _ in range(10):
            await self._sleep(0.3)
            if await self._js(picked) == want:
                self.log.append((n, "place", want))
                return
        raise FillError(f"{n}: picked {want!r} but the box holds {await self._js(picked)!r}")

    async def _phone(self, n, value):
        """The number box has its own country picker, preset from the visitor's location. India must be selected;
        the NATIONAL number is typed (the widget formats it as '90000 00000' and stores +91…)."""
        host = self._host(n)
        m = re.match(r"^\+91[\s-]*(.+)$", value.strip())
        if not m:
            raise FillError(f"{n}: expected an Indian (+91) number, got {value[:4]!r}…")
        country = f"(h => h && h.value ? String(h.value.country || '') : '')({host})"
        if await self._js(country) != "IN":
            await self._phone_country_india(n)
        await self._type_into(self._input(n), re.sub(r"\D", "", m.group(1)), n)
        if await self._js(country) != "IN":
            raise FillError(f"{n}: the country code is not India after typing")

    async def _phone_country_india(self, n):
        host = self._host(n)
        sel = f"(h => h ? __sr.one('spl-select', h) : null)({host})"
        await self._sleep(self.pacer.think())
        await self._click_deep(f"(s => s ? (__sr.one('button', s) || s) : null)({sel})", f"{n} country code", within=sel)
        await self._sleep(random.uniform(0.6, 1.0))
        search = f"(h => h ? __sr.inner(__sr.one('spl-dropdown-search', h)) : null)({host})"
        if await self._js(f"!!{search} && __sr.vis({search})"):
            if await self._js(f"__sr.active() !== {search}"):
                await self._click_deep(search, f"{n} country search")
            await self._type("India")
        rx = r"^India\b.*\+\s*91\b"
        opt = f"((h => __sr.opts(h))({host}).find(o => new RegExp({json.dumps(rx)}).test(o.t)) || {{}}).h || null"
        for _ in range(12):
            await self._sleep(0.35)
            if await self._js(f"!!({opt})"):
                break
        else:
            await self._key("Escape", "Escape", 27)
            raise FillError(f"{n}: India (+91) not found in the country list")
        await self._click_deep(opt, f"{n} country India", block="nearest")
        await self._sleep(random.uniform(0.4, 0.7))
        if await self._js(f"(h => h && h.value ? String(h.value.country || '') : '')({host})") != "IN":
            raise FillError(f"{n}: picked India but the country code did not change")
        self.log.append((n, "country", "India +91"))

    async def _sel(self, n):
        return json.loads(await self._js(f"""JSON.stringify((q => {{ if (!q) return null; const v = q.value;
            const ids = Array.isArray(v) ? v : (v === '' || v === null || v === undefined ? [] : [v]);
            return ids.map(id => __sr.label(q, id) || String(id)); }})({self._host(n)}))"""))

    async def _pick_options(self, n, labels, multi):
        q = self._host(n)
        want = [re.sub(r"\s+", " ", str(x)).strip() for x in labels if str(x).strip()]
        if not multi:
            want = want[:1]
        if not want:
            return
        cur = await self._sel(n)
        if cur is None:
            raise FillError(f"{n}: the question is not on the page")
        extra = [c for c in cur if c not in want]
        if extra:
            raise FillError(f"{n}: already holds {extra} — not changed blind")
        inp = f"__sr.inner({q}, 'input')"
        opts = f"JSON.stringify(__sr.opts({q}).map(o => o.t))"
        for w in want:
            if w in cur:
                continue
            await self._sleep(self.pacer.think())
            if not json.loads(await self._js(opts)):
                await self._click_deep(inp, f"{n} (open the list)")
            seen = []
            for i in range(14):
                await self._sleep(0.35)
                seen = json.loads(await self._js(opts))
                if w in seen:
                    break
                if i == 5 and await self._js(f"__sr.active() === ({inp})"):
                    await self._type(w[:30])          # a long list: narrow it by typing the option's start
            else:
                await self._key("Escape", "Escape", 27)
                raise FillError(f"{n}: no option exactly {w[:60]!r} (the list shows {[s[:30] for s in seen[:6]]})")
            took = False
            for attempt in range(1 if multi else 2):
                if attempt:
                    # the click on "Willing to relocate" landed one row up ("Local - looking for
                    # remote only"). A single choice is clicked once more, after the list is opened again; a second miss
                    # still stops the form (the read-back and the gate block it either way).
                    await self._sleep(random.uniform(0.6, 1.2))
                    if not json.loads(await self._js(opts)):
                        await self._click_deep(inp, f"{n} (open the list again)")
                    for _ in range(10):
                        await self._sleep(0.35)
                        if w in json.loads(await self._js(opts)):
                            break
                await self._sleep(random.uniform(0.3, 0.8))
                await self._click_deep(f"((__sr.opts({q}).find(o => o.t === {json.dumps(w)})) || {{}}).h || null",
                                       f"{n} = {w[:30]!r}", block="nearest")
                for _ in range(10):
                    await self._sleep(0.3)
                    cur = await self._sel(n) or []
                    if w in cur:
                        took = True
                        break
                if took:
                    break
                self.log.append((n, "select-missed", f"{w[:40]} -> {cur}"))
            if not took:
                raise FillError(f"{n}: {w[:40]!r} did not take after the click (holds {cur})")
            self.log.append((n, "select", w[:60]))
        if json.loads(await self._js(opts)):
            await self._key("Escape", "Escape", 27)          # a multi-select leaves its list open
            await self._sleep(random.uniform(0.2, 0.4))
        cur = await self._sel(n) or []
        if sorted(cur) != sorted(want):
            raise FillError(f"{n}: holds {cur}, intended {want}")

    async def _pick_radio(self, n, label):
        q, w = self._host(n), re.sub(r"\s+", " ", label).strip()
        radio = f"(__sr.all('spl-radio', {q}).find(r => __sr.norm(r.getAttribute('label')) === {json.dumps(w)}) || null)"
        if not await self._js(f"!!{radio}"):
            raise FillError(f"{n}: no option exactly {w[:60]!r}")
        if await self._sel(n) == [w]:
            return
        await self._sleep(self.pacer.think())
        await self._click_deep(f"(r => r ? (__sr.one('.c-spl-radio', r) || r) : null)({radio})", f"{n} = {w[:30]!r}", within=radio)
        for _ in range(10):
            await self._sleep(0.3)
            if await self._sel(n) == [w]:
                self.log.append((n, "radio", w[:60]))
                return
        raise FillError(f"{n}: {w[:40]!r} did not take after the click (holds {await self._sel(n)})")

    async def _tick(self, n, want):
        host = self._host(n)
        box = f"__sr.inner({host}, 'input[type=checkbox]')"
        state = await self._js(f"(b => b ? b.checked : null)({box})")
        if state is None:
            raise FillError(f"{n}: checkbox not found")
        if bool(state) == bool(want):
            return
        await self._sleep(self.pacer.think())
        await self._click_deep(box, f"{n} ({'tick' if want else 'untick'})", within=host)
        for i in range(3):         # a re-render can swallow the first click: look again, click ONCE more
            await self._sleep(random.uniform(0.3, 0.6))
            if bool(await self._js(f"(b => b ? b.checked : null)({box})")) == bool(want):
                self.log.append((n, "tick" if want else "untick", (self._fields.get(n).label if n in self._fields else n)[:60]))
                return
            if i == 0:
                await self._click_deep(box, f"{n} (again)", within=host)
        raise FillError(f"{n}: the box did not take the {'tick' if want else 'untick'}")

    # ---------------------------------------------------------------- work-history / education entries
    _MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
               "November", "December"]

    @classmethod
    def _sr_month(cls, txt):
        """'July 2024' / 'Jul 2024' -> ('July', 2024); 'present' -> None."""
        m = re.match(r"^\s*([A-Za-z]+)\.?\s+(\d{4})\s*$", txt or "")
        if not m:
            return None
        full = next((x for x in cls._MONTHS if x.lower().startswith(m.group(1).lower()[:3])), None)
        return (full, int(m.group(2))) if full else None

    @classmethod
    def _sr_entry_parts(cls, n, value):
        """The resolver's line -> the entry. Experience: 'Title | Company | July 2024 | present';
        education: 'School | Major | Degree | July 2020 | May 2024'."""
        p = [x.strip() for x in value.split("|")]
        if n == "sr.experience" and len(p) == 4 and p[0] and cls._sr_month(p[2]) and (p[3].lower() == "present" or cls._sr_month(p[3])):
            return {"title": p[0], "company": p[1], "from": cls._sr_month(p[2]), "to": cls._sr_month(p[3])}
        if n == "sr.education" and len(p) == 5 and p[0] and cls._sr_month(p[3]) and cls._sr_month(p[4]):
            return {"school": p[0], "major": p[1], "degree": p[2], "from": cls._sr_month(p[3]), "to": cls._sr_month(p[4])}
        return None

    def _sr_saved_js(self, n, e):
        """JS: true when the section lists a SAVED entry matching e (its text: title / school, company, the years)."""
        sec = self._host(n)
        words = ([e["title"], e["company"]] if n == "sr.experience" else [e["school"]]) + [str(e["from"][1])]
        if e.get("to"):
            words.append(str(e["to"][1]))
        tag = "oc-experience-entry" if n == "sr.experience" else "oc-education-entry"
        return f"""((s, W) => !!s && __sr.all({json.dumps(tag)}, s).some(x => !__sr.one('[data-test$=edit-form]', x)
            && W.every(w => __sr.norm(__sr.text(x)).toLowerCase().includes(w.toLowerCase()))))({sec}, {json.dumps([w for w in words if w])})"""

    async def _sr_free_pick(self, host, text, what):
        """An SR autocomplete that also takes free text (job title, company, institution): type the text, then click
        the suggestion reading EXACTLY it (the typed text is offered as itself). Escape would clear the box."""
        want = re.sub(r"\s+", " ", text).strip()
        await self._type_into(f"__sr.inner({host}, 'input')", want, what)
        opts = f"(h => {{ const o = __sr.opts(h); return o.length ? o : __sr.opts(); }})({host})"
        seen = []
        for _ in range(15):
            await self._sleep(0.4)
            seen = json.loads(await self._js(f"JSON.stringify({opts}.map(o => o.t))"))
            if want in seen:
                break
        else:
            raise FillError(f"{what}: {want!r} not among the suggestions {seen[:5]} — refusing to guess")
        await self._sleep(random.uniform(0.3, 0.7))
        await self._click_deep(f"(({opts}).find(o => o.t === {json.dumps(want)}) || {{}}).h || null", f"{what} option",
                               block="nearest")
        val = f"""(h => {{ const v = h ? h.value : null; return __sr.norm(typeof v === 'string' ? v
            : (v && (v.displayString || v.text || v.name || v.label)) || ''); }})({host})"""
        for _ in range(10):
            await self._sleep(0.3)
            if await self._js(val) == want:
                self.log.append((what, "pick", want))
                return
        raise FillError(f"{what}: picked {want!r} but the box holds {await self._js(val)!r}")

    async def _sr_pick_month(self, form, label, month, year, what):
        """A month-year date field: its text box does not take typed dates; open the picker, type the year into its
        Year box, click the month (aria-label 'July 1, 2024'); then the field holds that month (local time)."""
        H = f"__sr.all('spl-date-field', {form}).find(e => e.getAttribute('label') === {json.dumps(label)})"
        dlg = f"__sr.all('[role=dialog]', {H}).some(__sr.vis)"
        year_box = f"(__sr.all('input', {H}).find(i => i.getAttribute('aria-label') === 'Year') || null)"
        cell = f"(__sr.all('[role=gridcell]', {H}).find(e => e.getAttribute('aria-label') === {json.dumps(f'{month} 1, {year}')}) || null)"
        held = f"""(h => {{ const v = h ? h.value : null; if (!v) return ''; const d = new Date(v);
            return isNaN(d) ? '' : d.getFullYear() + '-' + (d.getMonth() + 1); }})({H})"""
        want = f"{year}-{self._MONTHS.index(month) + 1}"
        if await self._js(held) == want:
            return
        for attempt in range(2):
            try:
                if not await self._js(dlg):
                    await self._click_deep(f"__sr.inner({H}, 'input')", what)
                    for _ in range(10):
                        await self._sleep(0.3)
                        if await self._js(dlg):
                            break
                    await self._sleep(0.5)                   # the picker slides in: let it settle before clicking
                try:
                    await self._type_into(year_box, str(year), f"{what} year")
                except FillError as e_:
                    # the picker floats over the form and, while it settles, the hit test of
                    # the click on its Year box lands on its frame twice in a row. Then the box is focused directly and
                    # the year typed; the month the field ends up holding is checked below either way.
                    if "click point" not in str(e_) and "did not take focus" not in str(e_):
                        raise
                    await self._js(f"(e => {{ if (e) {{ e.focus(); if (e.select) e.select(); }} }})({year_box})")
                    if not await self._js(f"__sr.active() === ({year_box})"):
                        raise
                    await self._clear_focused()
                    await self._type(str(year))
                    await self._verify_typed(year_box, str(year), f"{what} year")
                    self.log.append((what, "year", f"{year} (focused directly: {str(e_)[:60]})"))
                for _ in range(10):
                    await self._sleep(0.3)
                    if await self._js(f"!!{cell}"):
                        break
                try:
                    await self._click_deep(cell, f"{what} {month} {year}", block="nearest")
                except FillError as e_:
                    if "click point" not in str(e_):
                        raise
                    await self._js(f"(c => {{ if (c) c.click(); }})({cell})")     # the same settling picker
                    self.log.append((what, "month", f"{month} {year} (clicked directly: {str(e_)[:60]})"))
                break
            except FillError:
                if attempt:
                    raise
                await self._sleep(1.0)
        for _ in range(10):
            await self._sleep(0.3)
            if await self._js(held) == want:
                self.log.append((what, "month", f"{month} {year}"))
                return
        raise FillError(f"{what}: picked {month} {year} but the field holds {await self._js(held)!r}")

    async def _sr_entry(self, n, value):
        """LinkedIn's and SAP's SR forms REQUIRE a work-history entry (SAP an education entry too), which
        held 8 postings. One entry, typed from the candidate's profile: Add -> the fields -> verify the editor -> Save -> verify
        the saved entry. An entry the page already lists that is not this one (a résumé parse) holds the form."""
        e = self._sr_entry_parts(n, value)
        if not e:
            raise FillError(f"{n}: no usable entry in {value!r}")
        sec = self._host(n)
        if await self._js(self._sr_saved_js(n, e)):
            self._entries_done[n] = value
            return
        tag = "oc-experience-entry" if n == "sr.experience" else "oc-education-entry"
        others = await self._js(f"(s => s ? __sr.all({json.dumps(tag)}, s).filter(x => !__sr.one('[data-test$=edit-form]', x)).length : -1)({sec})")
        if others:
            raise FillError(f"{n}: the page already lists {others} other entr(y/ies) — not ours to keep or delete")
        kind = "experience" if n == "sr.experience" else "education"
        form = f"__sr.one('[data-test={kind}-edit-form]', {sec})"
        if not await self._js(f"!!({form})"):
            await self._sleep(self.pacer.think())
            await self._click_deep(f"__sr.one('button', __sr.one('oc-button[data-test=add-{kind}]', {sec}))", f"{n}: Add")
            for _ in range(15):
                await self._sleep(0.3)
                if await self._js(f"!!({form})"):
                    break
            else:
                raise FillError(f"{n}: the entry editor did not open")
        auto = lambda dt: f"__sr.one('spl-autocomplete[data-test={dt}]', {form})"
        plain = lambda dt: f"__sr.inner(__sr.one('oc-input[data-test={dt}]', {form}))"
        if n == "sr.experience":
            await self._sr_free_pick(auto("job-title-autocomplete"), e["title"], f"{n} title")
            if e["company"]:
                await self._sleep(self.pacer.between_fields())
                await self._sr_free_pick(auto("company-autocomplete"), e["company"], f"{n} company")
        else:
            await self._sr_free_pick(auto("institution-autocomplete"), e["school"], f"{n} institution")
            for dt, v in (("education-major", e["major"]), ("education-degree", e["degree"])):
                if v and await self._js(f"!!({plain(dt)})"):
                    await self._sleep(self.pacer.between_fields())
                    await self._type_into(plain(dt), v, f"{n} {dt.split('-')[1]}")
        await self._sleep(self.pacer.between_fields())
        await self._sr_pick_month(form, "From", *e["from"], f"{n} from")
        cur_box = f"__sr.inner(__sr.one('oc-checkbox[data-test={kind}-current]', {form}), 'input[type=checkbox]')"
        if e["to"] is None:
            if not await self._js(f"(b => !!b && b.checked)({cur_box})"):
                await self._click_deep(cur_box, f"{n}: I currently work here")
                await self._sleep(0.5)
            if not await self._js(f"(b => !!b && b.checked)({cur_box})"):
                raise FillError(f"{n}: 'I currently work here' did not take the tick")
        else:
            await self._sleep(self.pacer.between_fields())
            await self._sr_pick_month(form, "To", *e["to"], f"{n} to")
        errs = await self._js(f"""(f => __sr.all('*', f).filter(x => __sr.vis(x) && /^please provide/i.test(__sr.norm(x.textContent))
            && !x.children.length).map(x => __sr.norm(x.textContent)))({form})""")
        if errs:
            raise FillError(f"{n}: the editor still asks: {errs[:3]}")
        await self._sleep(self.pacer.think())
        await self._click_deep(f"__sr.one('button', __sr.one('oc-button[data-test={kind}-save]', {form}))", f"{n}: Save")
        for _ in range(15):
            await self._sleep(0.3)
            if await self._js(self._sr_saved_js(n, e)):
                self._entries_done[n] = value
                self.log.append((n, "entry", value[:80]))
                return
        raise FillError(f"{n}: after Save the section does not list the entry")

    # ---------------------------------------------------------------- pages and read-back
    async def _read_now(self, names):
        out = {}
        for n in names:
            host, f_ = self._host(n), self._fields.get(n)
            if n == "sr.email":
                a_ = await self._js(f"(e => e ? e.value : null)({self._input(n)})")
                b_ = await self._js(f"(e => e ? e.value : null)({self.CONFIRM_EMAIL})")
                out[n] = a_ if (a_ is None or a_ == b_) else f"{a_} (the confirmation box holds {b_!r})"
            elif n == "sr.city":
                out[n] = await self._js(f"""(h => !h ? null : (h.value && typeof h.value === 'object'
                                            ? __sr.norm(h.value.displayString || h.value.text) : ''))({host})""")
            elif n == "sr.phone":
                out[n] = await self._js(f"(h => !h ? null : String((h.value && h.value.internationalFormat) || ''))({host})")
            elif n in ("sr.experience", "sr.education"):
                v_ = self._entries_done.get(n)
                e_ = self._sr_entry_parts(n, v_ or "")
                ok_ = await self._js(f"!!({host})")
                out[n] = None if not ok_ else (v_ if e_ and await self._js(self._sr_saved_js(n, e_)) else "")
            elif n == "sr.resume":
                t = await self._js(f"(h => h ? __sr.text(h) : null)({host})")
                out[n] = None if t is None else (self._resume_base if self._resume_base and self._resume_base in t else "")
            elif n in self._consent or self._qtype.get(n) == "checkbox":
                on = await self._js(f"(b => b ? b.checked : null)(__sr.inner({host}, 'input[type=checkbox]'))")
                out[n] = None if on is None else (list(f_.options[:1]) if on and f_ else [])
            elif n in self._qid and f_ and f_.kind in ("select", "multi", "radio"):
                cur = await self._sel(n)
                out[n] = None if cur is None else (cur if f_.kind == "multi" else (cur[0] if cur else ""))
            else:
                out[n] = await self._js(f"(e => e ? e.value : null)({self._input(n)})")
        return out

    async def discover_fields(self, known):
        """Page 1 filled: read it back (the next page replaces it), press "Next" — never anything that reads like
        Submit — and let the orchestrator's late pass fill the screening page. A page "Next" will not leave (a field
        it calls invalid) ends the walk; the read-back then shows what is missing."""
        if self._paged or not await self._js(f"__sr.vis({self.NEXT_BTN})"):
            return []
        label = await self._js(f"__sr.norm(({self.NEXT_BTN}).textContent)") or ""
        if not re.fullmatch(r"next", label, re.I) or re.search(self.SUBMIT_RE, label, re.I):
            raise FillError(f"the first page's button reads {label!r}, not 'Next' — refusing to click it")
        self._paged = True                       # one try: a page that will not move on is read back as it is
        here = [n for n in await self.present_in_order(sorted(known)) if n in known]
        snap = await self._read_now(here)
        await self._sleep(self.pacer.review())
        await self._click_deep(self.NEXT_BTN, "Next")
        for _ in range(40):
            await self._sleep(0.5)
            if await self._js("/\\/screening\\b/.test(location.pathname) && !!__sr.one('sr-screening-questions-form')"):
                break
        else:
            errs = await self._js("""JSON.stringify(__sr.all('[role=alert]').map(e => __sr.norm(e.textContent))
                                     .filter(Boolean).filter((x, i, a) => a.indexOf(x) === i).slice(0, 6))""")
            self.log.append(("<step>", "next", f"the page did not move on: {errs}"))
            return []
        self._snap.update({k: v for k, v in snap.items() if v is not None})
        await self._sleep(1.0)
        await self._install_guard()              # the screening page's own components and forms
        self.log.append(("<step>", "next", f"screening page after reading back {len(snap)} fields"))
        self.advanced = True
        await self._sleep(self.pacer.page_read())
        return []

    async def after_fill(self, fields, answers, fillable):
        """A question shown only for some answers is part of the application only when the page SHOWS it: shown, it
        is required as the company set it; not shown, it leaves the sheet (its drafted answer is never checked)."""
        if not self._cond or await self._js(f"__sr.vis({self.NEXT_BTN})"):
            return              # still on page 1: held anyway on the questions it never reached
        shown = set(await self.present_in_order([x.name for x in fields if x.name in self._qid]))
        for x in list(fields):
            qid = self._qid.get(x.name)
            if qid not in self._cond:
                continue
            if x.name in shown:
                x.required = self._cond[qid]
            else:
                fields.remove(x)
                answers.pop(x.name, None)
                self.log.append((x.name, "hidden", "a conditional question the form did not show"))

    async def read_fields(self, fields, files):
        names = [x.name for x in fields]
        here = set(await self.present_in_order(names))
        out = await self._read_now([n for n in names if n in here])
        for n in names:
            if n not in here:
                out[n] = self._snap.get(n)
        return out

    # ---------------------------------------------------------------- submit (guarded)
    async def _submit_rect(self):
        btn = self.SUBMIT_BTN
        ok = await self._js(f"""(b => {{ if (!b || !__sr.vis(b) || !{self._submit_rx()}.test(__sr.norm(b.textContent))) return false;
            b.scrollIntoView({{block: 'center', behavior: 'instant'}}); return true; }})({btn})""")
        if not ok:
            return None
        await self._sleep(0.35)
        return await self._js(f"""(b => {{ const r = b.getBoundingClientRect(); return {{x: r.left + r.width * (0.35 + Math.random() * 0.3),
            y: r.top + r.height / 2, text: __sr.norm(b.textContent).slice(0, 40)}}; }})({btn})""")

    async def _click_submit_once(self):
        r = await self._submit_rect()
        if not r:
            raise FillError("no Submit control found")
        await self._sleep(random.uniform(0.3, 0.6))
        r = await self._submit_rect()
        hit = await self._js(f"""(b => {{ const h = __sr.hit({r['x']}, {r['y']});
            return !!b && !!h && __sr.within(b, h) && {self._submit_rx()}.test(__sr.norm(b.textContent)); }})({self.SUBMIT_BTN})""")
        if not hit:
            raise FillError("Submit click point would not hit the Submit control — refused")
        await self._js("window.__fpAllow = 1")
        await self._click_xy(r["x"], r["y"])

    # the e-mailed authentication code's box: a visible text input that is none of the form's own fields
    _CODE_BOXES = """(() => {
      const mine = new Set([...Object.values(PI_MAP).map(s => __sr.one(s)), __sr.one('oc-input[data-test=personal-info-email-confirm-input]'),
                            __sr.one('sr-screening-questions-form')].filter(Boolean));
      const ok = e => __sr.vis(e) && !['hidden','file','checkbox','radio','submit','button'].includes(e.type)
                      && ![...mine].some(m => __sr.within(m, e));
      const hostLabel = e => { const h = e.getRootNode && e.getRootNode().host; return h ? (h.getAttribute('label') || '') : ''; };
      const desc = e => [e.id, e.name, e.getAttribute('aria-label'), e.placeholder, e.autocomplete, hostLabel(e)].join(' ');
      const all = __sr.all('input').filter(ok).filter(e => !/country|phone|tel|dial|search|zip|postal/i.test(desc(e)) && e.getAttribute('role') !== 'combobox');
      const singles = all.filter(e => e.maxLength === 1);
      return singles.length >= 4 ? singles : all.filter(e => /code|otp|verif|one.?time|auth/i.test(desc(e))).concat(
             all.length === 1 ? all : []).filter((e, i, a) => a.indexOf(e) === i); })()"""

    async def _enter_code(self, code):
        boxes_js = self._CODE_BOXES.replace("PI_MAP", json.dumps(self.PI))
        boxes = json.loads(await self._js(f"""JSON.stringify({boxes_js}.map(e => {{ e.scrollIntoView({{block: 'center', behavior: 'instant'}});
            const r = e.getBoundingClientRect(); return {{x: r.left + r.width / 2, y: r.top + r.height / 2, max: e.maxLength}}; }}))"""))
        self.log.append(("<email-code>", "found", f"{len(boxes)} box(es)"))
        if not boxes:
            raise FillError("code prompt shown but no code input found")
        if len(boxes) > 1 and len(boxes) < len(code):
            raise FillError(f"{len(boxes)} code boxes for a {len(code)}-char code — refusing to enter a partial code")
        await self._sleep(0.4)
        if len(boxes) == 1:
            await self._click_xy(boxes[0]["x"], boxes[0]["y"])
            await self._type(code)
        else:
            for b, ch in zip(boxes, code):
                await self._click_xy(b["x"], b["y"])
                await self._type(ch)
        self.log.append(("<email-code>", "typed", f"{len(code)} chars into {len(boxes)} box(es)"))

    async def _confirm_code(self):
        """After the code: some forms send on their own once the code is complete; otherwise the button next to the
        code box (Submit / Verify / Confirm / Continue) is clicked ONCE, inside the guard's window."""
        st, detail = await self._outcome(timeout=4.0, after_code=True)
        if st not in ("unknown",):
            return st, detail
        boxes_js = self._CODE_BOXES.replace("PI_MAP", json.dumps(self.PI))
        found = await self._js(f"""(() => {{ const box = {boxes_js}[0]; window.__srCodeBtn = null; if (!box) return null;
            const RX = /^(submit|verify|confirm|continue|send|done)( code| application)?$/i;
            for (let n = box, k = 0; n && k < 40; n = n.parentNode || n.host, k++) {{
              if (!n.querySelectorAll) continue;
              const b = __sr.all('spl-button, button', n).filter(x => __sr.vis(x) && RX.test(__sr.norm(x.textContent)))[0];
              if (b) {{ window.__srCodeBtn = b; return __sr.norm(b.textContent); }} }}
            return null; }})()""")
        if not found:
            return "gate_no_button", "code entered, but no button next to the code box — not sent blind"
        await self._sleep(random.uniform(0.5, 1.0))
        r = await self._js("""(b => { b.scrollIntoView({block: 'center', behavior: 'instant'}); const r = b.getBoundingClientRect();
            return {x: r.left + r.width * (0.35 + Math.random() * 0.3), y: r.top + r.height / 2}; })(window.__srCodeBtn)""")
        if not await self._js(f"(b => !!b && __sr.within(b, __sr.hit({r['x']}, {r['y']})))(window.__srCodeBtn)"):
            return "gate_no_button", f"the code's {found!r} button is covered — not clicked"
        try:
            await self._js("window.__fpAllow = 1")
            await self._click_xy(r["x"], r["y"])
            self.log.append(("<email-code>", "sent", f"pressed {found!r}"))
            return await self._outcome(timeout=40.0, after_code=True)
        finally:
            try:
                await self._js("window.__fpAllow = 0")
            except FillError:
                pass

    async def _outcome(self, timeout=30.0, after_code=False):
        waited = 0.0
        js = """JSON.stringify((() => {
          const t = __sr.text(document.body).slice(0, 80000);
          const sb = SUBMIT_BTN; const submitShown = __sr.vis(sb);
          const success = /thank you for (applying|your (application|interest))|thanks for applying|application (has been |was )?(successfully )?(submitted|received|sent)|we'?ve received your application|successfully applied/i.test(t);
          const codeBox = (CODE_BOXES).length > 0;
          return {url: location.href,
            confirmed: CONFIRM_URL.test(location.pathname) || (success && !submitShown),
            duplicate: /you have already applied|already applied (for|to) this|already (been )?submitted/i.test(t),
            captcha: __sr.all('iframe').some(f => /captcha-delivery|datadome|hcaptcha|recaptcha\\/api2\\/bframe|challenges\\.cloudflare/i.test(f.src || '')
                     && __sr.vis(f) && f.getBoundingClientRect().height > 60),
            gate: /authentication code|verification code|enter the code|code (we )?(sent|was sent)/i.test(t) && codeBox,
            badcode: /(incorrect|invalid|wrong|expired) (authentication |verification )?code|code (is |was )?(incorrect|invalid|expired|wrong)/i.test(t),
            errs: __sr.all('[role=alert]').map(e => __sr.norm(e.textContent)).filter(Boolean).filter((x, i, a) => a.indexOf(x) === i).slice(0, 4),
            tail: t.slice(-240)}; })())""".replace("SUBMIT_BTN", self.SUBMIT_BTN) \
            .replace("CODE_BOXES", self._CODE_BOXES.replace("PI_MAP", json.dumps(self.PI))) \
            .replace("CONFIRM_URL", f"new RegExp({json.dumps(self.CONFIRM_URL_RE)}, 'i')")
        st = {}
        while waited < timeout:
            await self._sleep(0.6)
            waited += 0.6
            try:
                st = json.loads(await self._js(js))
            except FillError:
                continue        # mid-navigation
            if st["confirmed"]:
                return "confirmed", st["url"]
            if st["duplicate"]:
                return "duplicate", "SmartRecruiters says this application was already submitted"
            if st["captcha"]:
                return "captcha", "a CAPTCHA challenge appeared — not solved by automation"
            if after_code:
                if st["badcode"]:
                    return "bad_code", "SmartRecruiters rejected the code"
                continue
            if st["gate"]:
                return "gate", st["url"]
            if st["errs"] and waited > 4:
                return "errors", "; ".join(st["errs"])[:400]
        return "unknown", (f"no confirmation within {int(timeout)}s — page {st.get('url', '?')[:110]} | "
                           f"end of page {st.get('tail', '')!r}")

    async def submit(self, company, fetch_code):
        """Click Submit ONCE; if SmartRecruiters e-mails an authentication code, fetch THIS company's fresh code,
        enter it and press the code's own button once. An unconfirmed outcome is reported, never re-clicked."""
        if not self.allow_submit:
            raise FillError("submit() refused: filler is in FILL-ONLY mode")
        if await self._js(f"__sr.vis({self.NEXT_BTN})"):
            raise FillError("SmartRecruiters: still on the first page ('Next' shown) — refusing to submit")
        global SUBMIT_STARTED
        SUBMIT_STARTED = True
        from datetime import datetime, timezone
        clicked_at = datetime.now(timezone.utc)
        state, detail = await self._submit_and_wait()
        if state == "gate":
            code = None
            for _ in range(12):                       # up to ~60s for the e-mail to land
                code = await asyncio.to_thread(fetch_code, company, clicked_at)
                if code:
                    break
                await self._sleep(5)
            if not code:
                return {"state": "gate_no_code", "detail": f"no fresh code for {company} after ~60s"}
            await self._sleep(random.uniform(1.5, 3.5))
            await self._enter_code(code)
            await self._sleep(random.uniform(0.8, 1.6))
            state, detail = await self._confirm_code()
            detail = f"email code accepted -> {detail}" if state == "confirmed" else detail
        return {"state": state, "detail": detail}


FILLERS = {"greenhouse": GreenhouseFiller, "ashby": AshbyFiller, "lever": LeverFiller, "workable": WorkableFiller,
           "workable_view": WorkableViewFiller,
           "recruitee": RecruiteeFiller, "bamboohr": BambooHRFiller, "breezy": BreezyFiller, "jobvite": JobviteFiller,
           "ripplehire": RippleHireFiller, "keka": KekaFiller,
           "jazzhr": JazzHRFiller, "dayforce": DayforceFiller, "smartrecruiters": SmartRecruitersFiller}


# ============================================================================================ orchestration
def _digits(x):
    return re.sub(r"\D", "", str(x or ""))


_ETHNICITY = re.compile(r"^(race|hispanic_ethnicity|ethnicity)$|hispanic|latin|\brace\b|ethnic", re.I)


def _prose_norm(x):
    """Text as a reader sees it: curly quotes straightened, every run of whitespace one space."""
    t = str(x or "").translate(str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "\u00a0": " "}))
    return re.sub(r"\s+", " ", t).strip()


def _matches(fld, want, got, race_declined=False):
    """Did the intended value actually land? Tolerant of cosmetic reformatting only."""
    # Greenhouse couples the EEOC race/ethnicity questions: declining race sets "Are you
    # Hispanic/Latino?" to "Decline To Self Identify" as well and HIDES the race question (verified
    # click-by-click). Declining is always legally safe and strictly more private, so for THIS PAIR
    # ONLY a decline in the DOM, or a hidden field we meant to decline, satisfies the intent.
    # Gender / veteran / disability are NOT covered: silently accepting a decline there would
    # override the candidate's stated answer.
    # Since the candidate self-identified (Asian, not Hispanic), race is normally ANSWERED — so a decline
    # in the DOM is only the form's coupling when race itself was deliberately declined on this sheet.
    if _ETHNICITY.search(fld.name) or _ETHNICITY.search(fld.label):
        if race_declined and got and g.DECLINE.search(str(got)):
            return True
        if got is None and g.DECLINE.search(str(want)):
            return True
    if fld.type == "input_file":
        return bool(got) and os.path.basename(str(want)) == got
    if isinstance(want, list) or isinstance(got, list):   # 'Male' vs ['Male'] (a one-chip multi-select)
        w_ = want if isinstance(want, list) else [want]
        g_ = got if isinstance(got, list) else ([got] if got else [])
        # the option 'Series C or D startup ' (trailing space) reads back without it: spaces at the
        # ends and doubled spaces are cosmetic; every other character must match
        sp = lambda xs: sorted(re.sub(r"\s+", " ", str(x)).strip() for x in xs)
        return sp(w_) == sp(g_)
    w, gv = str(want).strip(), str(got or "").strip()
    if w == gv:
        return True
    if not fld.is_select and _as_number(w) is not None and _as_number(w) == _as_number(gv):
        return True                                          # 11500 landed as 11,500 (a number field's own format)
    if not fld.is_select and gv and _prose_norm(w) == _prose_norm(gv):
        return True                                          # line breaks typed as spaces in an <input>; ’ vs 
    if fld.kind == "date":                                   # intended YYYY-MM-DD, the picker shows MM/DD/YYYY
        from datetime import datetime as _dt
        try:
            return _dt.strptime(w[:10], "%Y-%m-%d") == _dt.strptime(gv, "%m/%d/%Y")
        except ValueError:
            return False
    if fld.name == "phone" or fld.kind == "phone" or re.search(r"phone|mobile", fld.label, re.I):
        # '+91 90000 00000' == '+91 9000000000'; a 10-digit box holds the national number: '9000000000'
        return bool(gv) and (_digits(w) == _digits(gv) or (len(_digits(gv)) >= 10 and _digits(w).endswith(_digits(gv))))
    # Greenhouse's country-code picker displays '+91' for the option 'India +91'. That tolerance is for
    # code pickers ONLY: as a general select rule it would accept 'Not sure' for an intended 'No'.
    if fld.is_select and gv and re.search(r"country|code|phone", f"{fld.name} {fld.label}", re.I):
        return gv in w or w in gv
    return False


def resume_variant(cfg, title):
    """("fde", cfg pointing at the FDE résumé) when the job title matches a variant's `titles` pattern in config
    `resumeVariants` (a Forward Deployed / Solutions / Field Engineer résumé beside the default SWE one),
    else ("default", cfg). The variant's PDF is what gets uploaded and its text is what the answers are written from."""
    for name, v in (cfg.get("resumeVariants") or {}).items():
        if not (isinstance(v, dict) and v.get("titles") and v.get("resume")):
            continue
        if re.search(v["titles"], title or "", re.I) and os.path.exists(v["resume"]):
            c = dict(cfg)
            c["uploads"] = dict(cfg.get("uploads") or {}, resume=v["resume"])
            if v.get("text") and os.path.exists(v["text"]):
                c["textResume"] = v["text"]
            return name, c
    return "default", cfg


async def fill_posting(url, cfg, profile, resume_text, pacer=None, submit=False, fetch_code=None, token_hint=None,
                       description=None, cdp_http=None, keep_open=False):
    """Steps 1-3 (answer sheet) -> 4 (fill at human pace, incl. conditional / DOM-only fields) -> 5 (verify
    the READ-BACK) -> hard gate -> 6 (submit, only when asked AND everything holds). Greenhouse, Ashby or
    Lever: the platform's filler supplies the widgets; the pipeline and every gate are shared."""
    T, t_ = {}, [time.monotonic()]           # seconds per phase, for the Activity record (Canonical took 17 min: where?)

    def lap(name):
        now = time.monotonic()
        T[name] = round(T.get(name, 0) + now - t_[0], 1)
        t_[0] = now
    # parse + pre-screens + rules only: the answer model is paid for once the form has RENDERED (below)
    sheet = g.build_sheet(url, cfg, profile, resume_text, verify=False, token_hint=token_hint, description=description,
                          answer=False)
    variant, vcfg = resume_variant(cfg, sheet["meta"].get("title"))
    if variant != "default":
        # this job gets another résumé: its PDF, its text and a profile built from it; the rules run again on them
        import apply_with_browser_use as a
        cfg, profile, resume_text = vcfg, a.build_candidate_profile(vcfg), a.read_resume_text(vcfg) or ""
        sheet = g.build_sheet(url, cfg, profile, resume_text, verify=False, token_hint=token_hint,
                              description=description, answer=False)
    # the candidate's words "You can say 28.5L as Expected for indian companies" — a company headquartered in India gets
    # the 28.5 L expectation in its rules, its answer model and its pre-submit check (one profile for all three)
    pcfg, hq_note = ((cfg, "") if sheet.get("paused") or sheet.get("skip") or sheet.get("ai_directed")
                     else g.employer_pay_cfg(cfg, sheet["meta"], sheet["fields"]))
    if pcfg is not cfg:
        import apply_with_browser_use as a
        cfg, profile = pcfg, a.build_candidate_profile(pcfg)
        sheet = g.build_sheet(url, cfg, profile, resume_text, verify=False, token_hint=token_hint,
                              description=description, answer=False)
        sheet["meta"]["employer_hq"] = hq_note
    lap("prepare")
    meta, fields, answers = sheet["meta"], sheet["fields"], sheet["answers"]
    out = {"meta": meta, "fields": fields, "answers": answers, "readback": {}, "filled": [], "extra_fields": [],
           "fill_errors": [], "mismatches": [], "unanswered_required": [], "verdict": sheet["verdict"], "safe": False,
           "needs_you": list(sheet["needs_human"]), "blocked_submits": 0, "submission": None,
           "cost": sheet["usage"]["answer"]["cost"], "filler_log": [], "timings": T,
           "resume": os.path.basename(os.path.dirname((cfg.get("uploads") or {}).get("resume") or "")) or variant}
    if sheet.get("ai_directed"):
        return out                     # never opened: the candidate decides (see gh_fastpath.AI_DIRECTED)
    if sheet.get("skip"):
        out["skipped"] = sheet["skip"]  # the candidate's standing decision for roles that ask this: never opened
        return out
    if sheet.get("paused"):
        out["paused"] = sheet["paused"]  # onlyRolesOpenToIndia: never opened
        return out
    if _SANDBOX_BOARD.search(meta.get("company") or ""):
        # jobs.lever.co/linkedin is "Falconforge", Lever's integration test account ("Deauth
        # Test", "Kritika Bug Bash Job 2"); one application went there. A test board is never a real employer.
        out["skipped"] = f"a test / sandbox job board, not a real employer: {meta.get('company', '')[:60]!r}"
        return out
    if is_excluded(url, meta.get("company") or "", _fresh_excluded(cfg)):
        # the job list knows it only by its board name "cloudforge"; its form says "Cloudforge,
        # Part of Accenture" (skipCompanies: accenture). The employer's own name is checked too, before anything opens.
        out["skipped"] = f"a company you excluded: its form names it {meta.get('company', '')[:60]!r}"
        return out
    if _NOT_A_JOB.search(meta.get("title") or ""):
        # the FORM's title, not only the store's: Falconworks's "Open Source Contributor, Developer" is titled
        # "... - License Your Code" on its form, and went out on because only the store title was checked
        out["skipped"] = f"not a job listing: {meta.get('title', '')[:80]!r}"
        return out
    if meta.get("title") and not title_ok(meta.get("title")) and not urls_given(meta):
        # the job list said "Senior Software Engineer – AI", its form "ServiceNow Senior
        # Software Engineer - AI" (ServiceNow work: not the candidate's). The FORM's title must pass the candidate's title rules too (DevOps,
        # data engineering, support / QA, poor-fit families)
        out["skipped"] = f"the form's own job title is not one of your roles: {meta.get('title', '')[:80]!r}"
        return out
    # a REQUIRED field left for the candidate (source "human": the candidate's references, a Loom video, a Trailblazer id, a
    # take-home answer) makes the gate fail every time (unanswered_required). Such forms were still filled and checked:
    # ~12 of 37 holds in one round, 80-200 s of a worker each plus ~$0.20. When sending for real (not a hand-off, which
    # leaves the form for the candidate), they are held at once and the question goes to the candidate's queue as before.
    def _left_for_him():
        return [x.name for x in fields if x.required and answers.get(x.name) is not None
                and answers[x.name].source == "human"]

    def _hold_for_him():
        out["needs_you"] = sorted(set(out.get("needs_you") or []) | set(_left_for_him()))
        out["unanswered_required"] = _left_for_him()
        out["new_questions"], out["waiting_on"] = g.collect_questions(meta, fields, answers, out.get("verdict") or {},
                                                                      url=url)
        out["held_unfilled"] = True
        return out

    if submit and not keep_open and _left_for_him():
        return _hold_for_him()
    res = g.Resolver(cfg, meta, resume_text)
    f = FILLERS[meta["platform"]](pacer=pacer, allow_submit=submit, **({"cdp_http": cdp_http} if cdp_http else {}))
    f.meta = meta                  # a DOM-schema filler (Keka) maps the form API's fields onto the page
    errors, filled, extra_fields = out["fill_errors"], out["filled"], out["extra_fields"]

    async def fill_one(fld, a):
        await f._sleep(f.pacer.between_fields())
        try:
            await f.fill_field(fld, a)
            if fld.name in f.fitted:                     # cut to the field's limit: the answer is what was typed
                a.value = f.fitted.pop(fld.name)
                a.note = (a.note + "; " if a.note else "") + "shortened to fit the field's character limit"
            filled.append(fld.name)
        except FillError as e:
            # an OPTIONAL school list had neither IIT Example nor an "Other" entry, and that one
            # empty optional field held the whole application. A list without the candidate's answer leaves an optional field
            # empty (never a near match); a required one still holds.
            if not fld.required and fld.is_select and "exists exactly in the list" in str(e):
                a.value, a.source = "", "blank"
                a.note = (a.note + "; " if a.note else "") + "not in this form's list (no 'Other' either): optional, left empty"
                f.log.append((fld.name, "left-empty", "the candidate's answer is not in the list"))
                return
            errors.append({"field": fld.name, "error": str(e)})

    def fillable(a):
        return a is not None and a.value not in ("", None, []) and a.source not in ("human", "unresolved", "ask", "unsupported")

    try:
        await f.open(f.form_url(meta, url))
        lap("open")
        if hasattr(f, "schema_from_dom"):          # a platform without a form API: the rendered page lists the fields
            have = {x.name for x in fields}
            stop = g.add_fields(sheet, [x for x in await f.schema_from_dom() if x.name not in have], cfg, resume_text)
            if stop.get("skip"):
                out["skipped"] = stop["skip"]
                return out
            if stop.get("ai_directed"):
                out["needs_you"] = [g.AI_TRAP]
                return out
        # the answer model only NOW (a form that never renders cost a full answer sheet each try before ).
        # In a thread: a long model call must not stall the browser connection's event loop.
        await asyncio.to_thread(g.answer_sheet, sheet, cfg, profile)
        lap("answer")
        out.update(verdict=sheet["verdict"], needs_you=list(sheet["needs_human"]), cost=sheet["usage"]["answer"]["cost"])
        if submit and not keep_open and _left_for_him():      # the answer model left a required field for the candidate
            return _hold_for_him()
        byname = {x.name: x for x in fields}

        # 1) planned pass: every API field that is on the page now, top to bottom
        for name in await f.present_in_order([x.name for x in fields]):
            if fillable(answers.get(name)):
                await fill_one(byname[name], answers[name])

        # 2) discovery + late passes, until the form stops changing. Answering one field can reveal
        #    another (Greenhouse: `race` appears once `hispanic_ethnicity` is answered), and some fields
        #    exist only in the DOM (Greenhouse hispanic_ethnicity; Ashby's EEOC survey + consent box).
        known = {x.name for x in fields}
        for _round in range(5):
            progressed = False
            for syn in await f.discover_fields(known):
                known.add(syn.name)
                fields.append(syn); byname[syn.name] = syn; extra_fields.append(syn.name)
                a = g.normalize_answer(syn, res.resolve(syn)) if syn.kind != "unknown" else None
                answers[syn.name] = a if (a and a.value is not None) else g.Answer(
                    syn.name, "", "unresolved", 0.0, "DOM-only field with no rule — left for review", flagged=True)
                if fillable(answers[syn.name]):
                    await fill_one(syn, answers[syn.name]); progressed = True
            late = [n for n in await f.present_in_order([x.name for x in fields])      # API fields revealed late
                    if n not in filled and fillable(answers.get(n))
                    and not any(e["field"] == n for e in errors)]
            for n in late:
                await fill_one(byname[n], answers[n]); progressed = True
            if getattr(f, "advanced", False):      # a wizard moved to its next step: look at that step too
                f.advanced, progressed = False, True
            if not progressed:
                break

        if hasattr(f, "after_fill"):
            await f.after_fill(fields, answers, fillable)
        lap("fill")
        await f._sleep(f.pacer.review())
        files = {x.name: os.path.basename(str(answers[x.name].value)) for x in fields
                 if x.type == "input_file" and fillable(answers.get(x.name))}
        readback = await f.read_fields(fields, files)
        blocked_submits = await f._js("window.__fillOnlySubmits || 0")

        mismatches, absent = [], []
        race_declined = any(re.search(r"\brace\b|ethnic", f_.label + " " + f_.name, re.I) and answers.get(f_.name)
                            and g.DECLINE.search(str(answers[f_.name].value)) for f_ in fields)
        for fld in fields:
            a = answers.get(fld.name)
            if not fillable(a) or _matches(fld, a.value, readback.get(fld.name), race_declined):
                continue
            if readback.get(fld.name) is None and not fld.required:
                # listed by the API but never rendered on this page (Cresta's optional disability
                # question): nothing to fill, nothing wrong. A REQUIRED field missing still blocks.
                absent.append(fld.name)
                continue
            mismatches.append({"field": fld.name, "label": fld.label[:50], "intended": a.value,
                               "in_dom": readback.get(fld.name), "required": fld.required})

        verdict, u5 = await asyncio.to_thread(g.verify_sheet, fields, answers, meta, profile,   # the ONE judge
                                              filled_values=readback, assume=bool(cfg.get("assumeWhenClose")), cfg=cfg)
        # listed "Remote - India, Switzerland", form page "Pune", yet the check said the
        # role needs residence outside India; the form was held, retried after a code change (~$0.25) and held again. A
        # role whose own location NAMES India (the country or an Indian city) is open to India: there that objection is
        # dropped (kept in the verdict for the audit). Its objections to specific answers still block.
        if verdict.get("role_location_mismatch") and g.india_named_listing(meta.get("location"), meta.get("title")):
            verdict["role_location_mismatch"], verdict["role_location_overruled"] = False, (
                f"the listing itself names India ({str(meta.get('location'))[:60]})")
        # HARD rule (the candidate's review ): never "remote only" on an office / hybrid role, whatever chose it
        verdict.setdefault("issues", []).extend(g.remote_only_issues(fields, answers, meta, cfg, readback))
        needs_you = g.finalize_verdict(verdict, answers, cfg)   # safety DERIVED from blockers
        out["new_questions"], out["waiting_on"] = g.collect_questions(meta, fields, answers, verdict, url=url)   # ask-later queue
        # backstop for bare-"Remote" roles. NOT for a role whose own listing says India (Bangalore,
        # Hyderabad ...): a pause never retries, and Greenlabs (Bangalore) was paused over one wrong work-auth answer.
        # There the check's objection only holds the form (deferred: retried when the code changes).
        if (cfg.get("onlyRolesOpenToIndia") and verdict.get("role_location_mismatch")
                and g.india_open_role(meta.get("location"), meta.get("title")) is not True):
            out["paused"] = "verifier: the role requires living outside India"
        unanswered_required = [x.name for x in fields if x.required and not fillable(answers.get(x.name))
                               and (answers.get(x.name) is None or answers[x.name].source != "blank")]
        # HARD GATE — every one must hold: the judge found nothing to change, every intended value
        # provably LANDED, no fill errored, nothing required is empty, and nothing tried to submit
        # on its own while filling (a swallowed stray submit means something misfired: stop).
        safe = (bool(verdict.get("safe_to_submit")) and not mismatches and not errors
                and not unanswered_required and not blocked_submits)
        out.update(readback=readback, mismatches=mismatches, absent=absent, verdict=verdict, needs_you=needs_you,
                   unanswered_required=unanswered_required, safe=safe, blocked_submits=blocked_submits,
                   cost=out["cost"] + u5["cost"])
        lap("check")
        if submit and safe:
            out["submission"] = await f.submit(meta["company"], fetch_code)
            lap("submit")
        elif keep_open and not submit:
            out["_filler"] = f            # hand-off: the tab stays open for the candidate (see handoff_run)
    finally:
        out["filler_log"] = f.log
        if "_filler" not in out:
            await f.close()
    return out


@statelock.locked
def record(url, token, r, run_id, mode):
    """Write the outcome to the SAME state files the browser-use pipeline uses, so company dedup,
    the retry queue and the audit stay one consistent record across both paths."""
    import apply_with_browser_use as a
    from datetime import datetime
    sub_ = r.get("submission") or {}
    applied = a.load_applied("applied_jobs.json")
    cos = a.load_applied_companies(a.APPLIED_COMPANIES_FILE)
    na = a.load_not_applied(a.NOT_APPLIED_FILE)
    if sub_.get("state") in ("confirmed", "duplicate"):
        outcome = "submitted" if sub_["state"] == "confirmed" else "duplicate"
        reason = f"fast-path: {sub_.get('detail', '')}"
        applied.add(url); a.save_applied("applied_jobs.json", applied)
        cos.add(a._norm_company(token)); a.save_applied_companies(a.APPLIED_COMPANIES_FILE, cos)
        na.pop(url, None)
    elif r.get("paused") and sub_.get("state") not in ("confirmed", "duplicate"):
        outcome, reason = "paused", f"fast-path {g.PAUSED_TAG}: {r['paused']}"
        rec = na.get(url) or {"title": r["meta"]["title"], "company": token, "external_apply_url": url,
                              "ats": r["meta"].get("platform", "greenhouse"), "source": r["meta"].get("platform", "greenhouse"),
                              "first_seen": run_id, "attempts": 0}
        rec["last_attempt"], rec["reason"], rec["outcome"], rec["waiting_on"] = run_id, reason, outcome, []
        na[url] = rec
    elif r.get("skipped"):
        outcome, reason = "skipped", f"fast-path skipped by your decision: {r['skipped']}"
        rec = na.get(url) or {"title": r["meta"]["title"], "company": token, "external_apply_url": url,
                              "ats": r["meta"].get("platform", "greenhouse"), "source": r["meta"].get("platform", "greenhouse"),
                              "first_seen": run_id, "attempts": 0}
        rec["last_attempt"], rec["reason"], rec["outcome"], rec["waiting_on"] = run_id, reason, outcome, []
        na[url] = rec
    else:
        outcome = "deferred"
        if sub_:
            reason = f"fast-path submit {sub_.get('state')}: {sub_.get('detail', '')}"
        else:
            why = (r.get("needs_you") or r.get("unanswered_required") or [m["field"] for m in r.get("mismatches", [])]
                   or [e["field"] for e in r.get("fill_errors", [])])
            labels = {f_.name: f_.label for f_ in r.get("fields", [])}
            why = [f"{labels[w][:70]!r}" if w in labels else str(w) for w in why]   # the QUESTION, not a field id
            reason = f"fast-path not safe: {'; '.join(why)[:300]}"
        plat = r["meta"].get("platform", "greenhouse")
        rec = na.get(url) or {"title": r["meta"]["title"], "company": token, "external_apply_url": url,
                              "ats": plat, "source": plat, "first_seen": run_id, "attempts": 0}
        rec["attempts"] = rec.get("attempts", 0) + (1 if sub_ else 0)
        rec["last_attempt"], rec["reason"], rec["outcome"] = run_id, reason, outcome
        # held on questions only the candidate can answer: skipped until the candidate answers them (then re-eligible)
        prev_wait = list(rec.get("waiting_on") or [])
        rec["waiting_on"] = [] if sub_ else list(r.get("waiting_on") or [])
        # recruiter review postings were held again and again on the same question only the candidate can answer
        # (Lumenlabs x8, Riverpeak x6). Count consecutive holds on the same questions; candidate_pool parks at 2.
        rec["same_holds"] = (int(rec.get("same_holds") or 0) + 1 if rec["waiting_on"] and rec["waiting_on"] == prev_wait
                             else 1 if rec["waiting_on"] else 0)
        # a gate hold (not a submit error, which may be transient): what it depended on — candidate_pool skips the
        # posting while that is unchanged
        rec["held_with"] = None if sub_ else hold_signature(rec["waiting_on"])
        rec.pop("render_failures", None)       # it rendered this time
        na[url] = rec
    a.save_not_applied(a.NOT_APPLIED_FILE, na)
    a.append_apply_audit(a.APPLY_AUDIT_FILE, [{
        "run_id": run_id, "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "outcome": outcome, "mode": mode, "ats": r["meta"].get("platform", "greenhouse"), "title": r["meta"]["title"], "company": token,
        "reason": reason, "url": url, "model": "fastpath:" + g.MODEL, "steps": len(r["filled"]),
        "tokens": "", "cached_pct": "", "out_tokens": "", "cost_usd": round(r["cost"], 4)}])
    return outcome


# The same candidate pool _runners/apply_run.py applies to (kept in step with it by hand: that runner is
# a script, not an importable module). Remote, a core engineering title, not a non-IC role, and not a
# URL a past attempt proved dead, walled, or withheld for the candidate.
_CORE = re.compile(r"machine learning|ml engineer|ai engineer|applied|data scien|deep learning|nlp|llm|software engineer|"
                   r"backend|full ?stack|generative|agentic|platform|developer|infrastructure|"
                   # fit-approved, India-open roles this list used to drop (Databricks / Northlabs
                   # "Forward Deployed Engineer, Remote - India", Twilio "Principal Engineer", Cursor "AI Adoption
                   # Engineer"). Still out: support / success / QA / sales / SRE / data-eng / frontend titles.
                   r"forward.?deploy|research engineer|\bml ?ops\b|machine learning operations|product engineer|"
                   r"founding engineer|\b(senior|staff|principal) (software )?engineer\b|\bai\b[\w\s/&,-]{0,25}engineer|"
                   r"computer vision|"
                   # AI deployment / field / solutions engineers — the generic
                   # "\bai\b … engineer" above already takes "AI Field Engineer"; these add the AI-after forms
                   r"deployment engineer|\b(?:ai|ml|genai|llm)\b[\w\s/&,-]{0,25}(?:field|solutions?) engineer|"
                   r"(?:field|solutions?) engineer[\w\s,()/&|-]{0,30}\b(?:ai|ml|genai|llm|agents?|agentic|ai natives?)\b|"
                   # plain software titles the list missed ("Full-Stack" with a hyphen, Amazon-style
                   # "Software Development Engineer II" / "Software Dev Engr" / "SDE II", AI labs' "Member of
                   # Technical Staff") — 0 of ~6,000 postings a round were being kept
                   r"full[\s-]stack|software dev(?:elopment|\.)? (?:engineer|engr)|\bsde(?:\s*-?\s*(?:i{1,3}|[1-3]))?\b|"
                   r"member of (?:the )?technical staff|\bmts\b", re.I)
_NON_IC = re.compile(r"developer relations|dev ?rel\b|developer advocate|evangelis|community manager|community support|"
                     r"technical writer|advocate, |, advocate|"
                     # "Staff Product Manager - Modeling Platform" / "Sr. Engineering Manager - Core Platform"
                     # passed because "Platform" matched the engineer rule; the candidate is not a manager (product names such as
                     # "Password Manager" stay allowed)
                     r"\b(engineering|product|program|project|delivery|account|marketing|sales|people|hiring|office|"
                     r"operations|success|general|portfolio|partner(ship)?s?) manager\b|\bmanager,|^\s*manager\b|"
                     r"\bmanager of\b|\bdirector\b|\bhead of\b|\bvp\b|vice president", re.I)
_SKIP_CO = set()                    # extra company slugs to skip (config skipCompanies is the usual place)
# listings that are not jobs (Falconworks's "Software Developers & Founders - Earn from Your Unused Code" buys code)
# a name ENDING in "Sandbox" ("Falconforge", "Agoda Sandbox"); "Sandbox VR" and "SandboxAQ" are real companies
_SANDBOX_BOARD = re.compile(r"\bsandbox\s*$|\b(test|demo) (account|company|board|tenant)\b", re.I)
_NOT_A_JOB = re.compile(r"unused code|sell (?:us )?your (?:code|repos)|earn from your (?:code|repos)|licen[cs]e (?:your|yo\b)|"
                        r"open source contributors?(?:,| &| and) developers?", re.I)
# never internships / trainee programmes (Northfield "Intern - Software Development Engineer" went out )
_TOO_JUNIOR = re.compile(r"\bintern(?:ship)?s?\b|\btrainee\b|\bapprentice(?:ship)?\b|\bgraduate program", re.I)
# Above the candidate's level (~2 years, the candidate's call "we can skip"): of the first 462 applications 74 were Staff /
# Principal / Lead titles and 98 postings asked 6+ years — 1 interview came back. Skipped at apply time.
# "Member of Technical Staff" is AI labs' plain title, not a level: its "Staff" is not seniority (avra, )
_TOO_SENIOR = re.compile(r"\b(?:(?<!technical )staff|principal|distinguished|fellow|lead|head of|director|vp|"
                         r"vice president|architect)\b", re.I)
_YEARS_REQ = re.compile(
    r"(?:(?:minimum|min\.?|at least)\s+(?:of\s+)?)?\b(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*\d{1,2}\s*\+?\s*)?"
    r"(?:or more\s+)?years?['’]?s?\s+(?:of\s+)?(?:[\w/&.,+#-]+\s+){0,6}?"
    # "At least 8 years in software development" has no word "experience"
    r"(?:experience|exp\b|in (?:software|engineering|backend|the industry|industry|a similar role|professional)|"
    r"(?:professional|industry|hands-on) (?:work|software|engineering))", re.I)


# plain software titles worded differently ("Senior Back End Engineer", "Python Engineer", "Senior Payments
# Engineer" (Brightstack, India remote), "Distributed Systems Engineer", "Open Source Engineer - Python", "Growth Engineer",
# "SDK Engineer", "Engineer 2") were dropped before the AI fit check: about 50 remote roles in the store. Taken here,
# minus the families the candidate does not target (support / QA / sales / data / DevOps-SRE / security / hardware / GTM).
_MORE_CORE = re.compile(
    r"back[\s-]?end|distributed systems|microservices|full\s*s[ta]{2}ck|"
    r"(?<![\w.])(?:python|java|golang|node(?:\.?js)?|typescript|javascript|\.net|c#|c\+\+|rust|scala|kotlin|ruby|php|elixir)"
    r"(?![\w+#])[\w\s/#.+,()-]{0,25}\b(?:engineer|developer)\b|"
    r"\b(?:payments?|integrations?|sdk|cli|core|generalist|hardcore|graph|evaluations?|agents?|prompt(?:ing)?|"
    r"(?:prompting and )?context|reinforcement learning|open[\s-]source|applications?|"
    r"engineering productivity|ci|"
    # ML-systems IC titles the list dropped before the fit check (title probe of 90 common titles)
    r"inference|search|recommendations?|recommender|recommendation systems?|ranking|algorithms?)\s+(?:engineer|developer)\b|"
    r"^\s*(?:senior |sr\.? )?(?:engineer|developer)\s*(?:i{1,3}|[1-3])?\b", re.I)
_MORE_EXCL = re.compile(
    r"support|\bqa\b|quality|\btest|sales|success|customer|field|robot|autonom|hardware|firmware|embedded|mechanical|"
    r"electrical|civil|network|security|privacy|data engineer|analytics|devops|reliability|\bsre\b|annotation|trainer|"
    r"freelance|\bgtm\b|revops|\bit\b|operations|asset pipeline|3d|vision engineer|motion|flight|ground", re.I)


# the candidate's words: "customer-facing engineer jobs - this is my favourite". Forward-deployed, solutions / sales /
# pre-sales, customer, implementation, deployment, field, professional-services and integration engineers (and
# solutions / customer architects) are taken and queued FIRST; they get the candidate's FDE résumé (config resumeVariants.fde).
# Support / success / reliability titles stay out (not what the candidate chose).
CUSTOMER_FACING = re.compile(
    r"forward.?deploy|\bfde\b|deploy(?:ed|ment) engineer|field engineer|solutions? (?:engineer|architect|consultant)|"
    r"customer (?:engineer|architect|solutions? (?:engineer|architect))|implementation engineer|"
    r"(?:sales|pre-?sales) engineer|professional services engineer|consulting engineer|delivery engineer|"
    r"demo engineer|integrations? engineer|partner (?:solutions? )?engineer|onboarding engineer|value engineer|"
    r"technical (?:solutions|deployment) engineer|applied ai engineer|ai (?:solutions|deployment) (?:engineer|architect)",
    re.I)
_CF_EXCL = re.compile(r"support|success|reliability|\bsre\b|field service|field application", re.I)


def customer_facing(title):
    t = title or ""
    return bool(CUSTOMER_FACING.search(t)) and not _CF_EXCL.search(t)


# the candidate's words: "DevOps too, skip data engineering". DevOps / SRE / cloud / build-release / Kubernetes roles are
# taken (the candidate runs production Kubernetes, set up Prometheus + Grafana, hardened SSH, modest AWS). Data engineering stays
# out, and so do support-flavoured "reliability" and network / IT-ops titles.
DEVOPS = re.compile(
    r"dev ?sec ?ops|\bdevops\b|site reliability|\bsre\b|reliability engineer|cloud (?:infrastructure |platform |native )?"
    r"engineer|production engineer|release engineer|build (?:and release |& release )?engineer|ci ?/ ?cd engineer|"
    r"kubernetes engineer|infrastructure automation|gitops", re.I)
_DEVOPS_EXCL = re.compile(r"customer reliability|support|\bnoc\b|network|\bit\b|data engineer|field", re.I)


def devops(title):
    t = title or ""
    return bool(DEVOPS.search(t)) and not _DEVOPS_EXCL.search(t)


# the candidate's words "devops is not ok for remote also" (after office DevOps roles were dropped as not
# relevant): DevOps / SRE / cloud-infrastructure / sysadmin titles are OUT everywhere. This withdraws the candidate's 
# "DevOps too". Customer-facing titles stay in ("AI Deployment Engineer"); MLOps is not DevOps and stays.
_DEVOPS_ROLE = re.compile(DEVOPS.pattern + r"|\binfrastructure engineer|\bcloud (ops|operations)\b|\bfinops\b|"
                          r"\bplatform operations\b|\bsystems? administrat|\bsysadmin\b|\binfra engineer", re.I)

# the recruiter review (63 of 65 rejected applications failed on fit, not writing): role families the candidate does
# not fit. Performance / growth titles were taken for one night and rated reject (Riverworks, Canonical, Clearstack).
_POOR_FIT = re.compile(r"front[\s-]?end|\bmobile\b|\bandroid\b|\bios\b|\bvideo\b|servicenow|\bmaui\b|\bph\.?d\b|"
                       r"postdoc|research scientist|\bresearcher\b|performance engineer|benchmark|growth engineer|"
                       r"\bpackaging\b", re.I)


# the candidate's answer part-time / freelance AI-training gigs, in coding, software or AI domains only
# (Mindrift's "SWE-Bench AI Task Auditor - Freelance AI Trainer Project", not its audio or investment specialists)
AI_TRAINING = re.compile(r"\bai (data )?(trainer|tutor|task|evaluator|rater)|\b(llm|model|prompt) (trainer|evaluator|rater)|"
                         r"\brlhf\b|ai training|swe-?bench|coding expert|code reviewer.{0,20}\bai\b", re.I)
_AI_TRAINING_TECH = re.compile(r"\b(software|swe|coding|code|coder|python|java(script)?|typescript|c\+\+|golang|rust|"
                               r"developer|programming|programmer|engineer(ing)?|computer science|machine learning|\bml\b|"
                               r"data scien\w*)\b", re.I)
_AI_TRAINING_NOT = re.compile(r"\b(audio|music|investment|finance|financial|legal|law|medic\w*|nurs\w*|doctor|writ\w*|"
                              r"translat\w*|language specialist|chemistry|biology|physics|accounting)\b", re.I)


def ai_training(title):
    t = title or ""
    return bool(AI_TRAINING.search(t) and _AI_TRAINING_TECH.search(t) and not _AI_TRAINING_NOT.search(t))


# the candidate's answer data engineering NO. A title whose ROLE is "Data Engineer" stays out even when a core word rides
# along in its qualifiers (sent: "Senior Data Engineer (Databricks, MLOps, AWS)" passed on MLOps;
# Tripadvisor "Data Engineer II (Data Platform)" on platform). "Software Engineer, Data" is not this.
# Also a software role ON a data-engineering team ("SDE III - Data Engineering", "Software Engineer (Data Engineering)")
# and ETL / analytics-engineer titles. Customer-facing titles (the candidate's favourite) are exempt in title_ok.
_DATA_ENG_ROLE = re.compile(r"^\W*(?:(?:senior|sr\.?|staff|lead|principal|junior|jr\.?|associate|mid[- ]?level|founding|"
                            r"ii+|iv|i|\d+)\s+)*(?:big\s+)?data\s+engineer|\bdata engineering\b|\betl (developer|engineer)\b|"
                            r"^\W*(?:(?:senior|sr\.?|staff|lead)\s+)*analytics engineer", re.I)


# Support and QA / test-automation titles: out by the written filter ("Excluded: sales, support, QA, data-engineering,
# ...", the candidate's answer kept support out), but a core word riding along let them in
# ("Developer Support Engineer", "Software Development Engineer in Test" — 20 sent in December).
_SUPPORT_QA_ROLE = re.compile(r"\bsupport (engineer|specialist|developer|analyst|engineering)\b|\btechnical support\b|"
                              r"\bproduction support\b|\bapplication support\b|\bcustomer support\b|\bL[1-3] support\b|"
                              r"\bsdet\b|\b(in|for) test(ing)?\b|\bqa\b|\bquality assurance\b|\btest automation\b|\bautomation test|"
                              r"\btest engineer\b|\bengineer,? testing\b|\bsoftware testing\b|"
                              # "Senior Engineer - QMPP (Quality Management for product in
                              # production)", an automotive product-quality role, passed on "Senior Engineer"
                              r"\bquality (management|engineer\w*|control|inspection|manager|lead|specialist|analyst|"
                              r"auditor|assurance)\b|\bqmpp\b|\bsupplier quality\b", re.I)


def urls_given(meta=None):
    """True when the postings were given by hand (gh_filler --url): the candidate's own pick is not re-judged by title"""
    return os.environ.get("JOB_PIPELINE_BY_HAND") == "1"


def title_ok(title):
    """The titles the apply step takes (_CORE minus non-IC / not-a-job / too-junior). The collector applies it BEFORE
    the AI fit check : the AI approved jobs this step could never apply to (Airbnb "Operations Engineer")
    and each such check cost money."""
    # "Artificial Intelligence Engineer" (OneShot AI) and "Full - Stack Engineer" (HelloCounsel)
    # failed the rules their short forms pass ("AI Engineer", "Full Stack Engineer")
    t = re.sub(r"\bartificial intelligence\b", "AI", title or "", flags=re.I)
    t = re.sub(r"\bfull\s*-\s*stack\b", "Full Stack", t, flags=re.I)
    core = (bool(_CORE.search(t)) or bool(_MORE_CORE.search(t) and not _MORE_EXCL.search(t))
            or customer_facing(t) or ai_training(t))
    return (core and not _NON_IC.search(t) and not _NOT_A_JOB.search(t) and not _TOO_JUNIOR.search(t)
            and not (_DEVOPS_ROLE.search(t) and not customer_facing(t))
            and not (_DATA_ENG_ROLE.search(t) and not customer_facing(t)) and not _POOR_FIT.search(t)
            # AI-evaluation work (on the candidate's résumé) and AI-training gigs (the candidate's yes, ) stay in even if worded as QA
            and not (_SUPPORT_QA_ROLE.search(t) and not ai_training(t)
                     and not re.search(r"\bevals?\b|\bevaluation|\b(ai|ml|model|llm|genai)\b.{0,20}\bquality\b", t, re.I)))


_NUM_WORDS = {w: str(i) for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve "
                                                "thirteen fourteen fifteen".split())}
_NUM_WORD_YEARS = re.compile(r"\b(" + "|".join(_NUM_WORDS) + r")(?=\s*(?:\(\d+\)\s*)?\+?\s*(?:years?|yrs?)\b)", re.I)
# recruiter review "10+ yrs of experience" (Copperpeak) and "7+ years building backend systems" were missed
_YEARS_VERB = re.compile(r"\b(\d{1,2})\s*\+\s*years?\s+(?:of\s+)?(?:building|developing|working|writing|designing|shipping|"
                         r"programming|coding)\b", re.I)


def required_years(text):
    """The largest 'N+ years of ... experience' a posting asks for (lower bound of a range), or 0."""
    # Indeed's markdown escapes the dash ("5" backslash "-8 years") and it read as 8 (Genpact, Mapleworks, Teradyne):
    # 37 stored postings looked over the candidate's 5-year limit. Unescape first.
    t = re.sub(r"\\([-–+.*_()\[\]&#~])", r"\1", text or "")
    t = _NUM_WORD_YEARS.sub(lambda m: _NUM_WORDS[m.group(1).lower()], t)
    t = re.sub(r"\byrs?\b", "years", t, flags=re.I)
    found = _YEARS_REQ.findall(t) + _YEARS_VERB.findall(t)
    return max((int(n) for n in found if 0 < int(n) < 25), default=0)


# a posting whose own pay range tops out under the candidate's floor (config payFloorINR) is skipped:
# '15-18 LPA', 'up to 12 LPA', '$5-7/hr'
_LPA_RANGE = re.compile(r"(?:₹|inr|rs\.?)?\s*(\d{1,2}(?:\.\d{1,2})?)\s*(?:l|lpa|lakhs?|lacs?)?\s*(?:-|–|—|to)\s*(?:₹|inr|rs\.?)?\s*"
                        r"(\d{1,2}(?:\.\d{1,2})?)\s*(?:lpa|lakhs?|lacs?|l\b)", re.I)
_LPA_UPTO = re.compile(r"\b(?:up ?to|max(?:imum)?|not more than)\s*(?:₹|inr|rs\.?)?\s*(\d{1,2}(?:\.\d{1,2})?)\s*(?:lpa|lakhs?|lacs?)\b", re.I)
_INR_FULL = re.compile(r"(?:₹|inr|rs\.?)\s*(\d{1,2},\d{2},\d{3}|\d{6,8})\s*(?:-|–|—|to)\s*(?:₹|inr|rs\.?)?\s*(\d{1,2},\d{2},\d{3}|\d{6,8})"
                       r"(\s*(?:/|per|a)\s*(?:month|mo)\b)?", re.I)
_USD_HOURLY = re.compile(r"\$\s?(\d{1,3}(?:\.\d{1,2})?)\s*(?:(?:-|–|—|to)\s*\$?\s?(\d{1,3}(?:\.\d{1,2})?))?\s*(?:usd\s*)?"
                         r"(?:/\s*|per\s+|an\s+|a\s+)(?:hr|hour)\b", re.I)
_USD_ANNUAL = re.compile(r"\$\s?(\d{2,3})(?:,000|k)\s*(?:-|–|—|to)\s*\$?\s?(\d{2,3})(?:,000|k)\b", re.I)


def pay_ceiling_inr(text):
    """The highest annual pay a posting states, in INR (its ranges' tops), or None when it states none. A posting with
    several ranges (levels) counts its best one."""
    t = text or ""
    tops = []
    for lo, hi in _LPA_RANGE.findall(t):
        if 1 <= float(hi) <= 99 and float(lo) <= float(hi):
            tops.append(float(hi) * 100000)
    tops += [float(x) * 100000 for x in _LPA_UPTO.findall(t) if 1 <= float(x) <= 99]
    for lo, hi, monthly in _INR_FULL.findall(t):
        v = float(hi.replace(",", ""))
        tops.append(v * 12 if monthly else v)
    usd = g.fx_inr_per("USD")
    for lo, hi in _USD_HOURLY.findall(t):
        tops.append(float(hi or lo) * 2080 * usd)
    for lo, hi in _USD_ANNUAL.findall(t):
        tops.append(float(hi) * 1000 * usd)
    return max(tops) if tops else None


def pay_floor_of(cfg):
    """The annual-INR floor under which a posting's stated pay band is skipped, or None (apply anyway).
    payFloorINR is the candidate's floor ("skip if it is lower than 22" -> 1800000); it is kept apart from
    salaryMinimum, which also stands in for the candidate's expected pay when a form asks it."""
    if cfg.get("applyBelowPostedPay"):
        return None
    return cfg.get("payFloorINR") or cfg.get("salaryMinimum") or (cfg.get("experience") or {}).get("expectedCompensation")


def pay_below_floor(text, floor_inr, hourly_floor_usd=None):
    """True when the posting's stated pay tops out under the candidate's floor (annual INR, or the contract hourly rate)."""
    top = pay_ceiling_inr(text)
    if top is None or not (floor_inr or hourly_floor_usd):
        return False
    if hourly_floor_usd and _USD_HOURLY.search(text or "") and not (_LPA_RANGE.search(text) or _USD_ANNUAL.search(text)):
        # an hourly-only posting: the candidate's contract rate, with 10% leeway ($20/h kept, $15/h skipped)
        return top < float(hourly_floor_usd) * 0.9 * 2080 * g.fx_inr_per("USD")
    if not floor_inr:                # annual ranges: no floor (the candidate's call "Apply anyway")
        return False
    return top < float(floor_inr) * 0.97        # a top within 3% of the floor is a rounding difference, not a lower band


def too_senior(title, description, max_years=5):
    return bool(_TOO_SENIOR.search(title or "")) or required_years(description) > max_years


_REMOTE_LOC = re.compile(r"remote|anywhere|home[\s-]?based|telecommut|work from home|\bwfh\b", re.I)   # Canonical: "Home based - Worldwide"
_SKIP_REASONS = ("404", "410", "no longer exists", "no longer available", "no longer accepting", "no longer open",
                 "couldn't find", "could not find", "posting has closed", "posting is closed", "position has been filled",
                 "job is closed", "page not found", "hcaptcha", "captcha", "possible spam", "flagged as spam", "anti-spam",
                 "addresses ai assistants",
                 "submit unknown",   # it may have gone through: never re-submit blind — the candidate checks
                 "hand-off",         # filled and left open for the candidate (CAPTCHA forms): the candidate's to submit
                 "skipped by your decision",
                 "job-fit skip")     # re-judged on the full posting text and found out of scope 


# A per-CANDIDATE cap the employer enforces (OpenAI: "we have set up limits for applications") blocks every
# posting of that company, not just the one that bounced — retrying the others only burns a fill each.
_COMPANY_CAP = re.compile(r"limits? for applic|application limit|maximum (number of )?applications|too many applications|"
                          r"no need to apply to every role|limit submissions to \d+|limiting applications", re.I)   # Terraworks, Copperworks, ElevenLabs


def _excluded_companies(cfg):
    """Never apply here: the CURRENT employer (config employment.company) plus config excludeCompanies (board tokens
    or company names)."""
    names = {str(x).strip().lower() for x in (cfg.get("excludeCompanies") or []) if str(x).strip()}
    emp = cfg.get("employment") or {}
    if emp.get("current") and emp.get("company"):
        full = re.sub(r"[^a-z0-9 ]", " ", str(emp["company"]).lower())
        full = re.sub(r"\b(inc|incorporated|ltd|limited|llc|corp|corporation|co|pvt|private|unlimited)\b", " ", full)
        names |= {" ".join(full.split()), "".join(full.split())}
    # the candidate's decision skip the big IT-services firms — config
    # skipCompanies, matched as whole words inside the company name ("Wipro Technologies", "HCLTech", "TCS")
    names |= {"re:" + str(x).strip().lower() for x in (cfg.get("skipCompanies") or []) if str(x).strip()}
    return {n for n in names if n}


_FRESH_EXCL = {"t": 0.0, "set": None}


def _fresh_excluded(cfg):
    """The skip lists as config.yaml says NOW, re-read at most once a minute. A worker runs for hours on the config it
    started with: Swiftlabs was added to skipCompanies at 01:08 on and still sent at 02:16 by a worker
    started at 01:07. Union with the start-up lists, so a name is never dropped mid-run."""
    if _FRESH_EXCL["set"] is None or time.time() - _FRESH_EXCL["t"] > 60:
        base = _excluded_companies(cfg)
        try:
            import apply_with_browser_use as a
            _FRESH_EXCL["set"] = base | _excluded_companies(a.load_config())
        except Exception:
            _FRESH_EXCL["set"] = base
        _FRESH_EXCL["t"] = time.time()
    return _FRESH_EXCL["set"]


def is_excluded(url, company, excluded):
    """True if the posting belongs to an excluded company — by the board token in the URL or the company name."""
    if not excluded:
        return False
    toks = set()
    for m in (g.ASHBY_URL.search(url or ""), g.LEVER_URL.search(url or "")):
        if m:
            toks.add(m.group(1).lower())
    acct = g.workable_ids(url)[0] or g.extra_ids(url)[1]
    if acct:
        toks.add(acct.lower())
    gh = g.parse_url(url or "", company)[0] if g.GH_URL.search(url or "") else None
    if gh:
        toks.add(gh.lower())
    co = re.sub(r"[^a-z0-9 ]", " ", str(company or "").lower())
    co = re.sub(r"\b(inc|incorporated|ltd|limited|llc|corp|corporation|co|pvt|private|unlimited)\b", " ", co)
    toks |= {" ".join(co.split()), "".join(co.split())}
    if toks & excluded:
        return True
    name = " ".join(co.split())
    # SmartRecruiters names a company by its page id ("nttdata", "techmahindra"): "ntt data" is matched
    # with the spaces taken out as well
    flat = "".join(co.split())
    pats = [" ".join(re.sub(r"[^a-z0-9 ]", " ", e[3:]).split()) for e in excluded if e.startswith("re:")]
    return any(re.search(r"\b" + re.escape(p) + r"(tech)?\b", name)
               or (" " in p and re.search(r"\b" + re.escape(p.replace(" ", "")) + r"(tech)?\b", flat))
               for p in pats if p)


_TITLE_PLACE = {"remote", "india", "hybrid", "onsite", "on", "site", "bangalore", "bengaluru", "hyderabad", "pune", "chennai",
                "mumbai", "delhi", "ncr", "noida", "gurgaon", "gurugram", "kolkata", "ahmedabad", "ind", "in", "ka", "ts"}


def _title_key(title):
    """A job title as one role: lower case, punctuation and place words dropped ("Software Engineer II - Bangalore" and
    "Software Engineer II (Hyderabad)" are one role; "Software Engineer II (AI First Engineer)" is another)."""
    w = re.sub(r"[^a-z0-9+#]+", " ", (title or "").lower()).split()
    return " ".join(x for x in w if x not in _TITLE_PLACE)


def job_key(url, hint=None):
    """ONE identity per job, whatever URL reached it (Willowforge' Greenhouse job was stored
    twice — job-boards.greenhouse.io via Jobgether and job-boards.eu.greenhouse.io from its board — and the
    per-URL guard sent the same application twice). Platform + board + job id; host, query and slug ignored."""
    u = (url or "").strip()
    try:
        m = g.GH_JID.search(u)             # a Greenhouse job id is unique across boards: careers-site ?gh_jid= too
        if m:
            return f"greenhouse:{m.group(1)}"
        plat = g.platform_of(u, hint)
        if plat == "greenhouse":
            tok, jid = g.parse_url(u, hint)
            if jid:
                return f"greenhouse:{jid}"
        if plat in ("ashby", "lever"):
            m = {"ashby": g.ASHBY_URL, "lever": g.LEVER_URL}[plat].search(u)
            if m:
                return f"{plat}:{m.group(2).lower()}"
        if plat == "workable":
            acc, code = g.workable_ids(u)
            if code:
                return f"workable:{code.upper()}"
        if plat in g._EXTRA_FETCH:
            p2, tok, jid = g.extra_ids(u)
            if jid:
                return f"{p2}:{tok}:{jid}"
    except Exception:
        pass
    m = re.match(r"^(?:https?://)?(?:www\.)?([^/?#]+)([^?#]*)", u, re.I)
    return (m.group(1).lower() + m.group(2).rstrip("/")) if m else u


def applied_keys(applied):
    return {job_key(x) for x in applied or ()}


def _company_keys(url, company):
    """The names one employer goes by in our records: its display name and its ATS board token (Stoneforge's
    applications are logged as "terrafield", its store rows as "Stoneforge")."""
    import apply_with_browser_use as a
    keys = {a._norm_company(company or "")}
    try:
        plat = g.platform_of(url, company)
        if plat:
            keys.add(a._norm_company(_token_of(url, plat, company) or ""))
    except Exception:
        pass
    return {k for k in keys if k}


def _recent_rows(days):
    """One set of company keys per application submitted in the last `days` days (apply_audit.csv)."""
    import csv
    from datetime import datetime as _dt, timedelta as _td
    import apply_with_browser_use as a
    since = (_dt.now() - _td(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    out = []
    try:
        for r in csv.DictReader(open(a.APPLY_AUDIT_FILE, encoding="utf-8")):
            if r.get("outcome") == "submitted" and (r.get("timestamp") or "") >= since:
                ks = _company_keys(r.get("url") or "", r.get("company") or "")
                if ks:
                    out.append(ks)
    except OSError:
        pass
    return out


def _same_role_sent(url, company, title, aliases, exempt):
    """The submitted application (apply_audit.csv row) to the same employer with the same title, or None. Checked right
    before each application: another worker may have sent the role's twin posting since this pass's pool was built."""
    import csv
    import apply_with_browser_use as a
    ck = _company_keys(url, company)
    tk = _title_key(title)
    if not tk or (ck & set(exempt)):
        return None
    root = aliases.root(ck) or a._norm_company(company or "")
    try:
        for r in csv.DictReader(open(a.APPLY_AUDIT_FILE, encoding="utf-8")):
            if (r.get("outcome") == "submitted" and _title_key(r.get("title")) == tk and (r.get("url") or "") != url
                    and (aliases.root(_company_keys(r.get("url") or "", r.get("company") or ""))
                         or a._norm_company(r.get("company") or "")) == root):
                return r
    except OSError:
        pass
    return None


class _Aliases:
    """The names one employer goes by, joined across records . Greenfield was logged as
    "swiftfield" (jobs.workable.com/view) and as "northpeak" (its apply.workable.com account): the 3-per-60-days
    cap counted each name separately and let 6 through in one night. Every store row and every logged application
    links its display name with its job-board token; names linked through any row are one employer. Exempt
    marketplaces (Weekday) never link names: they post for many employers."""

    def __init__(self, store=(), exempt=()):
        self.p, self.exempt = {}, set(exempt)
        for j in store:
            self.add(_company_keys(j.get("external_apply_url") or "", j.get("company") or ""))
        try:
            import workable_jobs as wj
            import apply_with_browser_use as a
            for sub, name in wj.account_names().items():      # "northpeak" is "Greenfield"
                self.add({a._norm_company(sub), a._norm_company(name)})
        except Exception:
            pass

    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def add(self, keys):
        ks = sorted(k for k in keys if k and k not in self.exempt)
        for k in ks[1:]:
            ra, rb = self.find(ks[0]), self.find(k)
            if ra != rb:
                self.p[rb] = ra

    def root(self, keys):
        ks = sorted(k for k in keys if k)
        return self.find(ks[0]) if ks else None

    def counts(self, rows):
        for ks in rows:
            self.add(ks)
        out = {}
        for ks in rows:
            r = self.root(ks)
            out[r] = out.get(r, 0) + 1
        return out


def _recent_per_company(days):
    """{normalized company: applications submitted in the last `days` days}, from apply_audit.csv."""
    import csv
    from datetime import datetime as _dt, timedelta as _td
    import apply_with_browser_use as a
    since = (_dt.now() - _td(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    out = {}
    try:
        for r in csv.DictReader(open(a.APPLY_AUDIT_FILE, encoding="utf-8")):
            if r.get("outcome") == "submitted" and (r.get("timestamp") or "") >= since:
                for k in _company_keys(r.get("url") or "", r.get("company") or ""):
                    out[k] = out.get(k, 0) + 1
    except OSError:
        pass
    return out


def candidate_pool(store, applied, not_applied, platforms, india_only=False, excluded=frozenset(), hold_on_questions=True,
                   max_years=None, loc_ok=None, company_cap=None, cap_days=60, cap_exempt=(), pay_floor=None,
                   hourly_floor=None, office=None, office_ok=None):
    dead = {u for u, r in not_applied.items() if any(k in (r.get("reason") or "").lower() for k in _SKIP_REASONS)}
    if india_only:   # paused roles come back automatically when the flag is turned off
        dead |= {u for u, r in not_applied.items() if g.PAUSED_TAG in (r.get("reason") or "").lower()}
    capped = {(r.get("company") or "").lower() for r in not_applied.values() if _COMPANY_CAP.search(r.get("reason") or "")}
    known = g.load_known_answers()
    try:
        queue = json.load(open(g.QUESTIONS_FILE, encoding="utf-8"))
    except (OSError, ValueError):
        queue = {}
    # a posting waits only on questions STILL pending in the queue: one a rule now answers is removed from the
    # queue and must not hold the posting forever
    pending = {k for k, e in queue.items() if e.get("answer") in (None, "", [])
               and (k not in known or known[k].get("answer") in (None, "", []))}
    waiting = {u for u, r in not_applied.items() if any(k in pending for k in (r.get("waiting_on") or []))}
    if hold_on_questions:                  # held for your answers: no re-fill until you have answered
        dead |= waiting                    # (assumption mode retries them: most are now answered by assumption)
    else:                                  # ...but not forever: held twice on the same still-unanswered questions
        dead |= {u for u in waiting if int(not_applied[u].get("same_holds") or 0) >= 2
                 and all(k in pending for k in (not_applied[u].get("waiting_on") or []))}
    # held by the gate and nothing it depended on has changed since (code, settings, the candidate's answers): the same form
    # would be held the same way — skipped until something changes, or RETRY_HELD_AFTER_DAYS have passed
    base = _hold_base()
    dead |= {u for u, r in not_applied.items()
             if r.get("outcome") == "deferred" and r.get("held_with")
             and _attempt_age_days(r) < RETRY_HELD_AFTER_DAYS
             and r["held_with"] == hold_signature(r.get("waiting_on") or [], base)}
    # held on something no code change can supply (a recorded video, PAN / date of birth, a right-to-work
    # document, a file of the candidate's work, a live project URL, an outside Typeform): every code change re-filled these in
    # full each round (~100 s a worker each). They wait for the candidate, or RETRY_HELD_AFTER_DAYS.
    # ...but as soon as THE CANDIDATE'S data changes (config.yaml or the candidate's saved answers edited after the hold), they are tried again
    def _mtime(p_):
        try:
            return os.path.getmtime(p_)
        except OSError:
            return 0.0
    his_data = _his_data_time()
    dead |= {u for u, r in not_applied.items()
             if r.get("outcome") == "deferred" and _HUMAN_ONLY_HOLD.search(r.get("reason") or "")
             and _attempt_age_days(r) < RETRY_HELD_AFTER_DAYS
             and his_data < time.time() - _attempt_age_days(r) * 86400}
    # an identity question (PAN, Aadhaar, passport, date of birth, a photo) is on EVERY form of that
    # employer on that site: Bosch asked for PAN on 4 postings in a row with ~25 queued (SmartRecruiters visits are
    # scarce: DataDome). While such a hold waits, the employer's other postings on the same site wait with it.
    id_held = {(k, g.platform_of(u, r.get("company")))
               for u, r in not_applied.items() if u in dead and r.get("outcome") == "deferred"
               and _ID_HOLD.search(r.get("reason") or "") for k in _company_keys(u, r.get("company") or "")}
    code = _code_sig()                     # parked (the form never renders): back when the filler code changes
    dead |= {u for u, r in not_applied.items() if r.get("outcome") == "parked" and r.get("render_code") == code}
    # at most `company_cap` applications to one employer per `cap_days` (Canonical had 21, six in one day:
    # its recruiters see every one). Marketplaces that post for many employers (Weekday) are exempt (config).
    import apply_with_browser_use as _a
    exempt = {_a._norm_company(x) for x in (cap_exempt or ())}
    aliases = _Aliases(store, exempt)
    per_co = aliases.counts(_recent_rows(cap_days)) if company_cap else {}
    out, done_keys, pool_keys = [], applied_keys(applied), set()
    # a Workable job-board URL (jobs.workable.com/view/...) can be a role already applied to under its account URL:
    # the same employer + title counts as applied 
    # by employer under ALL its names (an account row may carry the subdomain "northpeak", the job-board
    # row the name "Greenfield")
    _ct = lambda j: (aliases.root(_company_keys(j.get("external_apply_url") or "", j.get("company") or ""))
                     or _a._norm_company(j.get("company") or ""), _title_key(j.get("title")))
    applied_ct = {_ct(j) for j in store if job_key(j.get("external_apply_url") or "") in done_keys}
    pool_ct = set()
    for j in store:
        u = j.get("external_apply_url") or ""
        k = job_key(u)
        if k in done_keys or k in pool_keys:
            continue                       # the same job under another URL: applied already, or already queued
        # Nemetschek posted "AI Vulnerability Engineer" twice (two posting ids). One was sent at
        # 06:37; the other was filled at 11:20 and held only because of another question. The same employer + the same
        # title is ONE role, on every site (before: Workable job-board URLs only). Marketplaces (Weekday) are exempt:
        # they post the same title for different employers.
        same_role = not (_company_keys(u, j.get("company") or "") & exempt)
        if same_role and (_ct(j) in applied_ct or _ct(j) in pool_ct):
            continue
        if (u in applied or u in dead or (j.get("company") or "").lower() in _SKIP_CO | capped
                or not (loc_ok or _REMOTE_LOC.search)(j.get("location") or "")
                or not title_ok(j.get("title"))):
            continue
        if india_only and g.india_open_role(j.get("location"), j.get("title")) is False:
            continue                       # the store already says it is restricted elsewhere: no request needed
        if "smartrecruiters.com/" in u and len(j.get("description") or "") < 400:
            continue                       # a one-line stub, not yet judged on the full posting (Amberworks)
        if id_held and any((k, g.platform_of(u, j.get("company"))) in id_held
                           for k in _company_keys(u, j.get("company") or "")):
            continue                       # this employer's form asks for an ID only the candidate can give (held above)
        if is_excluded(u, j.get("company"), excluded):
            continue                       # the current employer (and any company excluded in config)
        if max_years is not None and too_senior(j.get("title"), j.get("description"), max_years):
            continue                       # above the candidate's level (config maxRequiredYears)
        if (pay_floor or hourly_floor) and pay_below_floor(j.get("description"), pay_floor, hourly_floor):
            continue                       # the posting's own pay range tops out under the candidate's floor (review )
        if company_cap:
            cks = _company_keys(u, j.get("company") or "")
            if not (cks & set(exempt)) and per_co.get(aliases.root(cks), 0) >= company_cap:
                continue                   # already applied there enough times recently (under any of its names)
        # an office / hybrid
        # role is queued only when the strict office check (office_fit.py) said APPLY; one not judged yet waits
        if office_ok is not None and office and office(f"{j.get('location') or ''} {j.get('title') or ''}") \
                and not office_ok(j):
            continue
        if g.platform_of(u, j.get("company")) in platforms:
            out.append(j)
            pool_keys.add(k)
            if same_role:
                pool_ct.add(_ct(j))
    # NEWEST FIRST: early applicants get read; in the batch 6 of the first 9 (oldest) postings had
    # already closed. Companies are then queued in order of their newest posting.
    # the candidate's favourite kind first (customer-facing engineers, ), then newest first
    # REMOTE roles before office / hybrid ones
    return sorted(out, key=lambda j: (bool(office and office(f"{j.get('location') or ''} {j.get('title') or ''}")),
                                      not customer_facing(j.get("title")), -_posted_ts(j.get("date_posted"))))


def _office_ok():
    """job -> True when the strict office check (office_fit.json, the candidate's rule ) said APPLY"""
    import office_fit
    data = office_fit.load()
    return lambda j: office_fit.verdict(j.get("external_apply_url") or "", data) == "APPLY"


def _posted_ts(d):
    """Epoch seconds for a store date: ISO 8601 (Greenhouse / Ashby / Workable) or epoch ms (Lever). 0 if unknown."""
    from datetime import datetime, timezone
    if d in (None, ""):
        return 0.0
    s = str(d).strip()
    if re.fullmatch(r"\d{12,14}", s):
        return int(s) / 1000.0
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return 0.0


def _is_network_error(e):
    """A dropped connection (Wi-Fi / VPN) — not the posting's fault. Batch 13 lost the network and skipped
    48 postings in a row with 'Connection error' before ending."""
    name = type(e).__name__
    return (isinstance(e, (requests.ConnectionError, requests.Timeout, BrowserLost))
            or name in ("APIConnectionError", "APITimeoutError", "ConnectError", "ReadTimeout", "ConnectTimeout"))


def _wait_for_network(max_minutes=30):
    """Block until the job APIs and the LLM API answer again. False if still down after max_minutes."""
    import time
    probes = ("https://boards-api.greenhouse.io/v1/boards/gitlab", "https://api.anthropic.com")
    for i in range(int(max_minutes * 2)):
        try:
            if all(requests.get(p, timeout=10).status_code < 500 for p in probes):
                return True
        except requests.RequestException:
            pass
        if i == 0:
            print("    [network] down — waiting for it to come back (checking every 30s)")
        time.sleep(30)
    return False


def _run_posting(u, cfg, profile, resume_text, submit, fetch_code, hint, desc):
    """fill_posting under a deadline (jobTimeoutSeconds, default 20 min — Canonical's 33-question form took 17)."""
    deadline = float(cfg.get("jobTimeoutSeconds") or 1200)

    async def go():
        try:
            return await asyncio.wait_for(fill_posting(u, cfg, profile, resume_text, submit=submit, fetch_code=fetch_code,
                                                       token_hint=hint, description=desc), deadline)
        except asyncio.TimeoutError:
            raise PostingTimeout(f"the posting took longer than {deadline:.0f}s — abandoned")
    return asyncio.run(go())


_SWEPT = False


def _sweep_blank_tabs():
    """a worker stopped mid-posting (a round's time cap, a Chrome
    restart) leaves its tab behind; port 9333 had 12 blank tabs. Once per worker, in the background: close the blank
    tabs on THIS worker's own Chrome that are still blank 20 s later (a tab another worker is just opening has its page
    by then), keeping at least one tab so the window stays. Never 9222 / 9335 / 9337."""
    global _SWEPT
    if _SWEPT or CDP_HTTP.endswith((":9222", ":9335", ":9337")):
        return
    _SWEPT = True
    import threading

    def run():
        def blanks():
            d = requests.get(CDP_HTTP + "/json/list", timeout=5).json()
            pages = [x for x in d if x.get("type") == "page"]
            return pages, {x["id"] for x in pages if (x.get("url") or "") in ("about:blank", "")}
        try:
            first = blanks()[1]
            if not first:
                return
            time.sleep(20)
            pages, second = blanks()
            stale = sorted(first & second)
            n = 0
            for tid in stale[1 if len(pages) == len(stale) else 0:]:
                n += requests.get(f"{CDP_HTTP}/json/close/{tid}", timeout=5).ok
            if n:
                print(f"    [chrome] closed {n} leftover blank tab(s) on :{_CDP_PORT}", flush=True)
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()


def _ensure_apply_chrome(cfg):
    """Relaunch the dedicated apply Chrome if it is down (it did not survive a session restart). ALWAYS
    port 9333 + the job-pipeline profile, passed explicitly — the helper's default would be 9222, the
    user's LinkedIn bot browser."""
    import apply_with_browser_use as a
    if a._cdp_alive(CDP_HTTP):
        _sweep_blank_tabs()
        return
    assert not CDP_HTTP.endswith((":9222", ":9335", ":9337")), "the apply browser is never 9222 (LinkedIn bot) / 9335 / 9337"
    print(f"    [chrome] apply browser down — relaunching on :{_CDP_PORT}")
    # each worker's Chrome has its own profile (two Chromes cannot share one); 9333 keeps the original profile
    prof = a._DEFAULT_CDP_PROFILE if _CDP_PORT == "9333" else f"{a._DEFAULT_CDP_PROFILE}-{_CDP_PORT}"
    import signal, subprocess
    # a HUNG Chrome on this exact profile (CDP silent) makes every new one hand itself over to it and
    # exit: stop that one first. Exact profile + the port: never another worker's Chrome, never 9222.
    hung = subprocess.run(["pgrep", "-f", f"remote-debugging-port={_CDP_PORT} --user-data-dir={prof} "],
                          capture_output=True, text=True).stdout.split()
    for pid_ in hung:
        try:
            os.kill(int(pid_), signal.SIGKILL)
        except (OSError, ValueError):
            pass
    if hung:
        print(f"    [chrome] stopped {len(hung)} unresponsive Chrome process(es) on :{_CDP_PORT}")
        time.sleep(2)
    if not a._launch_cdp_chrome({**cfg, "browserCdpUrl": CDP_HTTP, "cdpChromeProfile": prof}, kill_first=False):
        print("    [chrome] ! relaunch did not bring CDP up")


_board_status = {}     # per run: Greenhouse board token -> HTTP status of the board itself


def _definitely_closed(plat, token, e, url=""):
    """Only a DEFINITIVE closure is recorded (so later runs skip it without a request): Ashby's clean
    jobPosting=null or Lever's API 404 (both LookupError); a Greenhouse job 404 on a board that still
    exists; or a board that is itself gone when its slug came from the URL (job-boards.greenhouse.io/
    clickhouse/...). A board 404 behind a custom domain may only mean the store's token hint is wrong —
    never recorded."""
    if isinstance(e, LookupError):
        return True
    resp = getattr(e, "response", None)
    if plat == "greenhouse" and resp is not None and resp.status_code == 404 and token:
        if token not in _board_status:
            try:
                _board_status[token] = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{token}",
                                                    headers=g.UA, timeout=12).status_code
            except requests.RequestException:
                _board_status[token] = None
        st = _board_status[token]
        if st == 200:
            return True                                    # the board is live; this job is not
        m = g.GH_URL.search(url or "")
        return st in (404, 410) and bool(m) and m.group(1).lower() == token.lower()   # slug from the URL itself
    return False


@statelock.locked
def _record_closed(url, token, plat, run_id):
    import apply_with_browser_use as a
    na = a.load_not_applied(a.NOT_APPLIED_FILE)
    rec = na.get(url) or {"title": "", "company": token, "external_apply_url": url, "ats": plat, "source": plat,
                          "first_seen": run_id, "attempts": 0}
    # wording matches both runners' skip-caches ("404", "no longer exists")
    rec["last_attempt"], rec["outcome"] = run_id, "dead"
    rec["reason"] = "fast-path: posting closed — 404 / no longer exists"
    na[url] = rec
    a.save_not_applied(a.NOT_APPLIED_FILE, na)


def _token_of(u, plat, hint=None):
    return ({"ashby": g.ASHBY_URL, "lever": g.LEVER_URL}[plat].search(u).group(1) if plat in ("ashby", "lever")
            else g.workable_ids(u)[0] if plat == "workable"
            else g.extra_ids(u)[1] if plat in g._EXTRA_FETCH else g.parse_url(u, hint)[0])


# ============================================================================================ hand-off
# Forms behind a CAPTCHA (BambooHR's reCAPTCHA, Lever's hCaptcha) are never solved by automation. Hand-off mode
# fills them in a SEPARATE, visible Chrome (:9335, its own profile — the rounds' :9333 browser never steals its
# focus), leaves each tab open with the submit guard released and a note on what needs the candidate, and watches: a tab
# that reaches the platform's confirmation is recorded as applied; a tab the candidate closes is recorded as such.
HANDOFF_CDP = "http://localhost:9335"
HANDOFF_PROFILE = "~/.cache/job-pipeline-handoff-chrome"
HANDOFF_STATUS = "handoff_status.json"


def handoff_candidates(store_all, not_applied, applied, cfg):
    """Postings for hand-off, newest first: CAPTCHA-blocked submits, BambooHR submits that never confirmed (no
    confirmation mail came), and BambooHR roles still in the pool (auto-submit is off there)."""
    out = []
    for u, r in not_applied.items():
        why = (r.get("reason") or "").lower()
        if u in applied or "hand-off" in why or r.get("outcome") in ("paused", "skipped"):
            continue
        if re.search(r"submit captcha|hcaptcha did not clear|captcha challenge", why) or (
                "submit unknown" in why and "bamboohr.com" in u):
            out.append(u)
    pool = candidate_pool(store_all, applied, not_applied, HANDOFF_ATS, india_only=bool(cfg.get("onlyRolesOpenToIndia")),
                          excluded=_excluded_companies(cfg), hold_on_questions=False, max_years=cfg.get("maxRequiredYears"),
                          loc_ok=lambda t: prefs.location_ok(cfg, t),
                          office=lambda t: prefs.office_role(cfg, t), office_ok=_office_ok())
    out += [j["external_apply_url"] for j in pool]
    byurl = {j.get("external_apply_url"): j for j in store_all}
    mx = cfg.get("maxRequiredYears")
    out = [u for u in out if mx is None or not too_senior((byurl.get(u) or not_applied.get(u) or {}).get("title"),
                                                          (byurl.get(u) or {}).get("description"), mx)]
    return list(dict.fromkeys(out))


@statelock.locked
def _mark_handoff(url, token, r, run_id, reason):
    import apply_with_browser_use as a
    na = a.load_not_applied(a.NOT_APPLIED_FILE)
    plat = r["meta"].get("platform", "")
    rec = na.get(url) or {"title": r["meta"].get("title", ""), "company": token, "external_apply_url": url,
                          "ats": plat, "source": plat, "first_seen": run_id, "attempts": 0}
    rec.update(last_attempt=run_id, outcome="deferred", waiting_on=[], reason=reason)
    na[url] = rec
    a.save_not_applied(a.NOT_APPLIED_FILE, na)


async def handoff_run(urls, cfg, profile, resume_text, hints, descs, run_id, watch_hours=12):
    import apply_with_browser_use as a
    if not a._cdp_alive(HANDOFF_CDP):
        assert not HANDOFF_CDP.endswith((":9222", ":9333")), "the hand-off browser is its own Chrome"
        if not a._launch_cdp_chrome({**cfg, "browserCdpUrl": HANDOFF_CDP, "cdpChromeProfile": HANDOFF_PROFILE},
                                    kill_first=False):
            print("  ! the hand-off browser did not start"); return
    live, status = [], {}

    def save():
        json.dump(status, open(HANDOFF_STATUS, "w", encoding="utf-8"), indent=1, ensure_ascii=False)

    async def poll():
        for item in list(live):
            u, token, r, f = item
            try:
                st = await f.handoff_state()
            except Exception:
                st = "gone"
            if st == "open":
                continue
            live.remove(item)
            name = f"{r['meta'].get('company')} — {r['meta'].get('title', '')[:60]}"
            if st in ("confirmed", "duplicate"):
                record(u, token, {**r, "submission": {"state": st, "detail": "submitted by you after hand-off"}},
                       run_id, "HANDOFF")
                status[u].update(state="submitted by you" if st == "confirmed" else "already applied (ATS says)")
                print(f"  ✓ {name}: {status[u]['state']}")
            else:
                _mark_handoff(u, token, r, run_id, "hand-off tab closed without a confirmation — apply by hand if still wanted")
                status[u].update(state="tab closed without a confirmation")
                print(f"  - {name}: tab closed without a confirmation")
            try:
                await f.c.stop()          # the tab itself stays: closing it is the candidate's
            except Exception:
                pass
            save()

    for u in urls:
        plat = g.platform_of(u, hints.get(u))
        if not plat:
            continue
        token = _token_of(u, plat, hints.get(u))
        try:
            r = await fill_posting(u, cfg, profile, resume_text, submit=False, token_hint=hints.get(u),
                                   description=descs.get(u), cdp_http=HANDOFF_CDP, keep_open=True)
        except Exception as e:
            print(f"  skip {u[:70]}: {type(e).__name__}: {str(e)[:90]}")
            continue
        f, meta = r.get("_filler"), r["meta"]
        name = f"{meta.get('company')} — {meta.get('title', '')[:60]}"
        if not f:
            why = r.get("paused") or r.get("skipped") or "form not opened"
            print(f"  - {name}: not handed off ({str(why)[:90]})")
            if r.get("paused") or r.get("skipped"):
                record(u, token, r, run_id, "HANDOFF")
            continue
        labels = {x.name: x.label for x in r["fields"]}
        notes = ([f"answer: {labels.get(n, n)[:80]}" for n in dict.fromkeys(r.get("needs_you", []) + r.get("unanswered_required", []))]
                 + [f"check: {labels.get(m['field'], m['field'])[:80]}" for m in r.get("mismatches", [])]
                 + [f"fill: {labels.get(e['field'], e['field'])[:80]}" for e in r.get("fill_errors", [])])
        await f.handoff_release(notes)
        _mark_handoff(u, token, r, run_id, "hand-off: filled and left open for you in the hand-off browser (CAPTCHA + Submit)")
        status[u] = {"name": name, "url": u, "needs_you": notes, "safe_otherwise": bool(r.get("safe")),
                     "state": "waiting for you", "at": run_id}
        save()
        live.append((u, token, r, f))
        print(f"  ▶ ready: {name}" + (f" | needs you: {'; '.join(notes)[:160]}" if notes else " | all fields done"))
        await poll()
    print(f"\nhand-off: {len(live)} tab(s) waiting in the hand-off browser — solve the CAPTCHA and press Submit in each")
    deadline = time.time() + watch_hours * 3600
    while live and time.time() < deadline:
        await asyncio.sleep(5)
        await poll()
    for u, *_ in live:
        status[u].update(state="still open when the watch ended — check by hand")
    save()


def _short(v, n=300):
    v = "; ".join(map(str, v)) if isinstance(v, (list, tuple)) else ("" if v is None else str(v))
    return v if len(v) <= n else v[:n] + "…"


def _event_detail(r, url, token, plat, outcome, started):
    """Everything the Activity view shows for one application: every question with the answer given, where the
    answer came from and what the form held afterwards, plus what the checker and the gate decided."""
    sub_, v = r.get("submission") or {}, r.get("verdict") or {}
    labels = {f_.name: f_.label for f_ in r.get("fields", [])}
    lab = lambda n: labels.get(n) or n
    fields = []
    for f_ in r.get("fields", []):
        a_ = r["answers"].get(f_.name)
        fields.append({"q": _short(f_.label, 200), "required": bool(f_.required), "select": bool(f_.is_select),
                       # whole answers (they were cut at 600 / 300 characters): answer_review.py reads them back
                       "answer": _short(a_.value if a_ else "", 6000), "from": a_.source if a_ else "",
                       "note": _short(a_.note if a_ else "", 200), "on_form": _short(r["readback"].get(f_.name), 6000)})
        if f_.is_select and f_.options:      # answer_review.py judges a pick against the form's own choices
            fields[-1]["options"] = [_short(o_, 80) for o_ in f_.options[:30]]
            # its pay list ran 1..50; the log kept 1..30, and the review called the right
            # pick ("32", on the form after filling) "not an option". A longer list keeps the picked option(s) and says
            # how many there were
            if len(f_.options) > 30:
                got = a_.value if a_ and isinstance(a_.value, list) else [a_.value] if a_ and a_.value else []
                fields[-1]["options"] += [_short(o_, 80) for o_ in f_.options[30:] if o_ in got]
                fields[-1]["options"].append(f"(… {len(f_.options)} options in all; only the first 30 and the picked one shown)")
    return dict(
        company=r["meta"].get("company") or token, title=r["meta"].get("title", ""), url=url, platform=plat,
        location=r["meta"].get("location", ""), employer_hq=r["meta"].get("employer_hq") or "",
        outcome=outcome, safe=bool(r.get("safe")),
        submit=sub_.get("state", ""), submit_detail=_short(sub_.get("detail", ""), 400),
        timings=r.get("timings") or {},
        resume=r.get("resume") or "",               # which résumé was sent: SWE (default) or FDE
        paused=r.get("paused") or "", skipped=r.get("skipped") or "",
        filled=len(r.get("filled", [])), questions=len(r.get("fields", [])),
        fill_errors=[{"q": lab(e["field"]), "error": _short(e["error"], 300)} for e in r.get("fill_errors", [])],
        mismatches=[{"q": m["label"], "intended": _short(m["intended"], 200), "on_form": _short(m["in_dom"], 200)}
                    for m in r.get("mismatches", [])],
        needs_you=[_short(lab(x), 200) for x in r.get("needs_you", [])],
        unanswered_required=[_short(lab(x), 200) for x in r.get("unanswered_required", [])],
        blockers=[{"q": _short(lab(i.get("field", "")), 200), "problem": _short(i.get("problem", ""), 400)}
                  for i in v.get("issues", []) if i.get("severity") == "blocker"],
        warnings=[{"q": _short(lab(i.get("field", "")), 200), "problem": _short(i.get("problem", ""), 400)}
                  for i in v.get("issues", []) if i.get("severity") != "blocker"],
        your_call=[{"q": lab(n), "answer": _short(a_.value, 200), "note": _short(a_.note, 160)}
                   for n, a_ in r["answers"].items() if a_.source == "candidate"],
        legal_waivers=[{"q": lab(n), "answer": _short(a_.value, 200)} for n, a_ in r["answers"].items()
                       if a_.source == "rule:legal-waiver"],
        new_questions=r.get("new_questions") or 0, stray_submits=r.get("blocked_submits") or 0,
        steps=[f"{a} {d}".strip() for f_, a, d in r.get("filler_log", []) if f_ == "<email-code>" or a == "sms-consent"],
        cost=round(r.get("cost") or 0, 4), seconds=round(time.time() - started, 1), fields=fields)


def main():
    ap = argparse.ArgumentParser(description="Fast-path for Greenhouse, Ashby, Lever and Workable. FILL-ONLY unless --submit is given.")
    ap.add_argument("--url", action="append")
    ap.add_argument("--limit", type=int, default=1)
    # bamboohr is NOT drawn by default: on all 3 BambooHR submits stayed on the form with reCAPTCHA
    # frames on the page and no confirmation email came (never solved by automation) — its roles go to the candidate by hand
    ap.add_argument("--ats", default=DEFAULT_ATS, help="platforms to draw from the pool (comma list)")
    ap.add_argument("--shard", default="", help="i/n: only the companies whose name hashes to i of n — two workers on one "
                                                "job site split it by company, so one employer never gets two at once")
    ap.add_argument("--submit", action="store_true", help="actually SUBMIT applications judged SAFE")
    ap.add_argument("--show", action="store_true", help="print every field: intended answer vs what is in the DOM")
    ap.add_argument("--questions", action="store_true", help="list the questions queued for you, then exit")
    ap.add_argument("--handoff", type=int, metavar="N", help="fill up to N CAPTCHA-blocked postings in the visible "
                    "hand-off browser and leave them for you to submit (never solves a CAPTCHA)")
    args = ap.parse_args()
    if args.questions:
        import apply_with_browser_use as a
        pruned = g.prune_answered_questions(a.load_config())
        if pruned:
            print(f"({pruned} queued question(s) are now answered automatically — no longer listed)")
        try:
            q = json.load(open(g.QUESTIONS_FILE, encoding="utf-8"))
        except (OSError, ValueError):
            q = {}
        # hide questions asked ONLY by roles that are paused / skipped / already sent — answering them
        # would change nothing right now (they come back if onlyRolesOpenToIndia is turned off)
        import apply_with_browser_use as a
        na_ = a.load_not_applied(a.NOT_APPLIED_FILE)
        inactive = {f"{(r.get('company') or '').lower()}|{(r.get('title') or '')[:40].lower()}" for r in na_.values()
                    if r.get("outcome") in ("paused", "skipped")}
        def _live(e):
            for job in e.get("asked_by", []):
                co, _, ti = job.partition(" — ")
                if not any(k.split("|")[1] and ti[:40].lower().startswith(k.split("|")[1][:30]) and
                           (co.lower().split()[0] in k.split("|")[0] or k.split("|")[0] in co.lower()) for k in inactive):
                    return True
            return False
        pending = sorted((e for e in q.values() if e.get("answer") in (None, "", []) and not e.get("moot") and _live(e)),
                         key=lambda e: (-e.get("required_on", 0), -len(e.get("asked_by", []))))
        print(f"{len(pending)} question(s) waiting for your answer ({g.QUESTIONS_FILE}):\n")
        for i, e in enumerate(pending, 1):
            tag = f"REQUIRED on {e['required_on']} form(s)" if e.get("required_on") else "optional"
            print(f"{i:>3}. {e['question'][:160]}\n     [{tag}; asked by {', '.join(e['asked_by'][:3])}]")
            if e.get("options_seen"):
                print(f"     options: {e['options_seen'][:10]}")
            print(f"     why: {e.get('why', '')[:160]}")
        return
    import apply_with_browser_use as a
    from datetime import datetime
    cfg = a.load_config()
    profile, resume_text = a.build_candidate_profile(cfg), a.read_resume_text(cfg) or ""
    H, A_, P_ = cfg["emailImapHost"], cfg.get("emailAddress") or cfg["email"], str(cfg.get("emailAppPassword") or "")
    fetch_code = lambda company, since: a._imap_fetch_verification_code(H, A_, P_, max_age_minutes=20,
                                                                         company=company, since=since)
    run_id, mode = datetime.now().strftime("%Y-%m-%d %H:%M:%S"), ("SUBMIT" if args.submit else "FILL-ONLY")
    urls = args.url or []
    if urls:
        os.environ["JOB_PIPELINE_BY_HAND"] = "1"      # the candidate's own picks: the form-title rule does not apply (urls_given)
    store_all = _load_list("external_jobs.json")
    hints = {j.get("external_apply_url"): j.get("company") for j in store_all}
    titles = {j.get("external_apply_url"): j.get("title") for j in store_all}
    descs = {j.get("external_apply_url"): j.get("description") for j in store_all}   # for the residence pre-screen
    if args.handoff:
        cands = urls or handoff_candidates(store_all, a.load_not_applied(a.NOT_APPLIED_FILE),
                                           set(_load_list("applied_jobs.json")), cfg)
        print(f"hand-off | run {run_id} | {len(cands)} candidate(s), filling up to {args.handoff}")
        asyncio.run(handoff_run(cands[:args.handoff], cfg, profile, resume_text, hints, descs, run_id))
        return
    if urls:
        order = [[u] for u in urls]
    else:
        if args.submit:
            try:                                             # before the pool: a settled one is applied or re-queued
                settle_unclear_submits(cfg, run_id, store_all)
            except Exception as e:                           # never let the mailbox check stop a batch
                print(f"  unclear-submit check skipped: {type(e).__name__}: {str(e)[:120]}")
        applied = set(_load_list("applied_jobs.json"))
        pool = candidate_pool(store_all, applied, a.load_not_applied(a.NOT_APPLIED_FILE), set(args.ats.split(",")),
                              india_only=bool(cfg.get("onlyRolesOpenToIndia")), excluded=_excluded_companies(cfg),
                              hold_on_questions=not cfg.get("assumeWhenClose"),
                              max_years=cfg.get("maxRequiredYears"), loc_ok=lambda t: prefs.location_ok(cfg, t),
                              company_cap=cfg.get("maxApplicationsPerCompany"), cap_days=cfg.get("perCompanyWindowDays", 60),
                              cap_exempt=cfg.get("perCompanyCapExempt") or (),
                              pay_floor=pay_floor_of(cfg),
                              hourly_floor=(cfg.get("experience") or {}).get("contractHourlyRateUSD"),
                              office=lambda t: prefs.office_role(cfg, t), office_ok=_office_ok())
        queues, seen_u = {}, set()
        cap_exempt = {a._norm_company(x) for x in (cfg.get("perCompanyCapExempt") or ())}
        aliases = _Aliases(store_all, cap_exempt)
        aliases.counts(_recent_rows(cfg.get("perCompanyWindowDays", 60)))
        for j in pool:                     # one ATTEMPTED posting per company per run spreads a batch across
            if j["external_apply_url"] in seen_u:
                continue                   # the store holds some URLs twice
            seen_u.add(j["external_apply_url"])
            # keyed by the employer under all its names (Greenfield / northpeak: two queues, two sends a pass)
            ck_ = _company_keys(j["external_apply_url"], j.get("company") or "")
            qk = (aliases.root(ck_) if not (ck_ & cap_exempt) else None) or (j.get("company") or "").lower()
            queues.setdefault(qk, []).append(j["external_apply_url"])   # companies;
        order = list(queues.values())      # a DEAD posting hands over to that company's next one
        if args.shard:                     # Greenhouse held a third of the queue; two workers share it
            import hashlib
            si, sn = (int(x) for x in args.shard.split("/"))
            # salted per round (JOB_PIPELINE_SHARD_SALT, set by pipeline_round.sh for all its workers alike):
            # with a fixed split, the companies left when a round's tail is cut came back to the same worker every
            # round; now they spread over all the site's workers of the next round
            salt = os.environ.get("JOB_PIPELINE_SHARD_SALT", "")
            order = [q for k, q in queues.items() if int(hashlib.md5((salt + k).encode()).hexdigest(), 16) % sn == si]
            print(f"  shard {si}/{sn}: {len(order)} of {len(queues)} companies")
    print(f"fast-path {mode} | run {run_id}")
    ev.emit("apply_start", run_id=run_id, mode=mode, limit=args.limit, companies=len(order), postings=sum(len(q) for q in order),
            target=min(args.limit, len(order)), step=os.environ.get("JOB_PIPELINE_STEP", ""),
            queue=[{"company": hints.get(q[0]) or "", "url": q[0]} for q in order[:args.limit]])
    done = sub_n = 0
    stop_all = False
    walled_noted = set()
    for q in order:
        if done >= args.limit or stop_all:
            break
        stop_ = _stop_requested()               # a clean stop between applications, for every worker
        if stop_:
            print(f"\n  stop file {stop_} found — ending this batch before the next application")
            ev.emit("note", text="Stopped on request (stop file) between applications.")
            break
        for u in q:
            plat = g.platform_of(u, hints.get(u))
            w_ = _walled(plat) if plat else None
            left = (float(w_.get("t") or 0) + float(w_.get("hours") or BOTWALL_HOURS) * 3600 - time.time()) if w_ else 0
            mine = {p_ for p_ in (args.ats or "").split(",") if p_}
            if (w_ and args.submit and mine and all(_walled(p_) for p_ in mine) and 0 < left <= WALL_WAIT_MIN * 60):
                # the Ashby worker of a round that starts while Ashby rests used to skip every posting and
                # end, leaving Ashby idle until the round after (~1 h more). When every site of this worker rests and
                # the rest ends soon, the worker waits for it (the stop file still ends the wait).
                until = time.strftime("%H:%M", time.localtime(time.time() + left))
                print(f"  every site of this worker is resting ({plat} until {until}): waiting for it instead of ending",
                      flush=True)
                ev.emit("note", text=f"{plat}: resting until {until}; this worker waits for it.")
                while _walled(plat) and not _stop_requested():
                    time.sleep(30)
                if _stop_requested():
                    stop_all = True
                    break
                w_ = None
            if plat and w_:
                if plat not in walled_noted:
                    walled_noted.add(plat)
                    w_ = _walled(plat)
                    hrs = w_.get("hours") or BOTWALL_HOURS
                    print(f"  skip {plat} postings: its bot wall was seen at {w_.get('at')} — left alone for {hrs:g} h")
                    ev.emit("note", text=f"{plat}: bot wall seen at {w_.get('at')}; its postings wait {hrs:g} hours.")
                continue
            if not plat:
                print(f"  skip {u[:70]}: not a posting on a supported ATS")
                ev.emit("apply_skip", url=u, company=hints.get(u) or "", reason="not a posting on a supported job board")
                continue
            token = ({"ashby": g.ASHBY_URL, "lever": g.LEVER_URL}[plat].search(u).group(1) if plat in ("ashby", "lever")
                     else g.workable_ids(u)[0] if plat == "workable"
                     else g.extra_ids(u)[1] if plat in g._EXTRA_FETCH else g.parse_url(u, hints.get(u))[0])
            if is_excluded(u, hints.get(u) or token, _fresh_excluded(cfg)):
                print(f"  skip {token}: excluded company (current employer / excludeCompanies) — never applied to")
                ev.emit("apply_skip", url=u, company=hints.get(u) or token, reason="a company you excluded")
                continue
            if args.submit:
                # HARD, always on: never the same JOB twice — whatever the company policy, and even when
                # the URL was passed explicitly (auto-selection filtered this, but --url bypassed it).
                done_urls = _load_list("applied_jobs.json")
                if u in set(done_urls) or job_key(u, hints.get(u)) in applied_keys(done_urls):
                    print(f"  skip {token}: this exact job is already applied to")
                    ev.emit("apply_skip", url=u, company=hints.get(u) or token, reason="already applied to this job")
                    continue
                if not urls:
                    twin = _same_role_sent(u, hints.get(u) or token, titles.get(u), aliases, cap_exempt)
                    if twin:
                        print(f"  skip {token}: the same role ({titles.get(u)!r}) was already sent under another posting "
                              f"on {(twin.get('timestamp') or '')[:16]}")
                        ev.emit("apply_skip", url=u, company=hints.get(u) or token,
                                reason="the same role was already applied to under another posting")
                        continue
                # the per-company cap again, right before each application: the pool is built once per
                # pass, and another worker (or the other pass) may have applied to this employer since
                cap_ = cfg.get("maxApplicationsPerCompany")
                if cap_ and not urls:
                    ex_ = {a._norm_company(x) for x in (cfg.get("perCompanyCapExempt") or ())}
                    ck_ = _company_keys(u, hints.get(u) or token)
                    if not (ck_ & ex_):
                        n_ = aliases.counts(_recent_rows(cfg.get("perCompanyWindowDays", 60))).get(aliases.root(ck_), 0)
                        if n_ >= cap_:
                            print(f"  skip {token}: {n_} applications to this employer in the last "
                                  f"{cfg.get('perCompanyWindowDays', 60)} days (limit {cap_})")
                            ev.emit("apply_skip", url=u, company=hints.get(u) or token,
                                    reason=f"per-company limit reached ({n_} in {cfg.get('perCompanyWindowDays', 60)} days)")
                            continue
                if (cfg.get("oneApplicationPerCompany", True)
                        and a._norm_company(token) in a.load_applied_companies(a.APPLIED_COMPANIES_FILE)):
                    print(f"  skip {token}: company already applied (oneApplicationPerCompany)")
                    ev.emit("apply_skip", url=u, company=hints.get(u) or token,
                            reason="already applied to this company (one application per company)")
                    continue
            started = time.time()
            ev.emit("apply_open", url=u, company=hints.get(u) or token, platform=plat, n=done + 1)
            _ensure_apply_chrome(cfg)
            try:
                try:
                    global SUBMIT_STARTED
                    SUBMIT_STARTED = False
                    r = _run_posting(u, cfg, profile, resume_text, args.submit, fetch_code, hints.get(u), descs.get(u))
                except Exception as e:
                    timed_out = isinstance(e, PostingTimeout)
                    if not (_is_network_error(e) or timed_out):
                        raise
                    if SUBMIT_STARTED:   # it may already have gone through: quarantine, never re-send
                        cause = ("the posting ran past its deadline" if timed_out else
                                 "the browser connection dropped" if isinstance(e, BrowserLost) else "the internet dropped")
                        print(f"    [network] lost AFTER Submit on {u[:70]} ({cause}) — recorded as unknown, NOT retried")
                        ev.emit("apply_skip", url=u, company=hints.get(u) or token, problem=True,
                                reason=f"{cause} right after Submit: it may have gone through — check by hand")
                        if args.submit:
                          with statelock.held():
                            import apply_with_browser_use as a_
                            na_ = a_.load_not_applied(a_.NOT_APPLIED_FILE)
                            rec_ = na_.get(u) or {"title": "", "company": token, "external_apply_url": u, "ats": plat,
                                                  "source": plat, "first_seen": run_id, "attempts": 0}
                            rec_.update(last_attempt=run_id, outcome="deferred", waiting_on=[], held_with=None,
                                        reason=f"fast-path submit unknown: {cause} after the Submit click — check by hand")
                            na_[u] = rec_; a_.save_not_applied(a_.NOT_APPLIED_FILE, na_)
                        continue
                    if timed_out:
                        raise                          # -> skipped below; the next round tries it again
                    # never let an outage burn the queue: wait it out, then retry THIS posting once
                    if not _wait_for_network():
                        print("    [network] still down after 30 min — stopping this batch")
                        ev.emit("note", text="No internet for 30 minutes: this apply batch stopped.", problem=True)
                        stop_all = True
                        break
                    print("    [network] back — retrying this posting" if not isinstance(e, BrowserLost) else
                          f"    [chrome] connection lost ({str(e)[:70]}) — reconnecting, retrying this posting once")
                    _ensure_apply_chrome(cfg)
                    SUBMIT_STARTED = False
                    r = _run_posting(u, cfg, profile, resume_text, args.submit, fetch_code, hints.get(u), descs.get(u))
            except (LookupError, requests.HTTPError) as e:
                dead = _definitely_closed(plat, token, e, u)
                print(f"  skip {u[:70]}: {'posting closed' if dead else type(e).__name__}: {str(e)[:80]}")
                ev.emit("apply_skip", url=u, company=hints.get(u) or token, problem=not dead,
                        reason="the posting is closed" if dead else f"could not open it ({type(e).__name__}: {str(e)[:200]})")
                if dead and args.submit:
                    _record_closed(u, token, plat, run_id)
                continue                       # -> this company's next posting
            except BotWall as e:
                _set_wall(plat, e)
                print(f"  skip {u[:70]}: {e} — {plat} left alone for {BOTWALL_HOURS} h")
                ev.emit("apply_skip", url=u, company=hints.get(u) or token, problem=True, reason=str(e))
                continue
            except Exception as e:
                print(f"  skip {u[:70]}: {type(e).__name__}: {str(e)[:90]}")
                parked = ""
                # Breezy moved some boards to a React page (no data-position; MAPLEGRID errored 20 rounds running)
                if args.submit and ((isinstance(e, FillError) and "never rendered" in str(e))
                                    or (isinstance(e, ValueError) and "no data-position" in str(e))):
                    n_ = _record_render_fail(u, token, plat, run_id, e)
                    parked = (f" — parked after {n_} in a row" if n_ >= PARK_AFTER_RENDER_FAILS
                              else f" ({n_} in a row; parked at {PARK_AFTER_RENDER_FAILS})")
                    print(f"    form never rendered{parked}")
                ev.emit("apply_skip", url=u, company=hints.get(u) or token, problem=True,
                        reason=f"error: {type(e).__name__}: {str(e)[:300]}{parked}")
                continue
            done += 1
            v, sub_ = r["verdict"], r.get("submission") or {}
            print(f"\n[{done}] {r['meta']['company']} — {r['meta']['title'][:50]}")
            if r.get("skipped"):
                print(f"    - skipped (your decision): {r['skipped'][:110]}")
            if r.get("paused"):
                print(f"    - paused (onlyRolesOpenToIndia): {r['paused'][:110]}")
            print(f"    filled {len(r['filled'])} | extra {len(r['extra_fields'])} | fill errors {len(r['fill_errors'])} "
                  f"| mismatches {len(r['mismatches'])} | ${r['cost']:.3f} | stray submits swallowed: {r['blocked_submits']}")
            for e in r["fill_errors"]:
                print(f"    ! fill error   {e['field']}: {e['error'][:110]}")
            for x in r.get("absent", []):
                print(f"    · not on page  {x} (optional; listed by the API, never rendered)")
            for m in r["mismatches"]:
                print(f"    ! mismatch     {m['field']} ({m['label']}): intended {m['intended']!r} / DOM {m['in_dom']!r}")
            for x in r.get("needs_you", []):
                print(f"    ? needs you    {x}")
            for x in r.get("unanswered_required", []):
                lab_ = next((f_.label for f_ in r["fields"] if f_.name == x), x)
                print(f"    ! required unanswered  {lab_[:90]}")
            if r.get("new_questions"):
                print(f"    + {r['new_questions']} new question(s) queued for you in questions_for_you.json")
            cand = [n for n, a_ in r["answers"].items() if a_.source == "candidate"]
            for n in cand:
                print(f"    ~ your call    {n}: {r['answers'][n].value!r} ({r['answers'][n].note[:70]})")
            # Accepted legal waivers (arbitration, jury-trial waivers) are conditions of applying — shown
            # every time, so none is ever accepted silently on the candidate's behalf.
            for n, a_ in r["answers"].items():
                if a_.source == "rule:legal-waiver":
                    print(f"    ! legal waiver {n}: {str(a_.value)[:80]!r}")
            for fld_, act, det in r.get("filler_log", []):
                if fld_ == "<email-code>":
                    print(f"    code step    {act}: {det}")
                elif act == "sms-consent":
                    print(f"    ~ sms        {det}")
            if args.show:
                for fld_ in r["fields"]:
                    a_ = r["answers"].get(fld_.name)
                    val = "" if not a_ else (a_.value if not isinstance(a_.value, list) else "; ".join(map(str, a_.value)))
                    dom = r["readback"].get(fld_.name)
                    dom = "; ".join(map(str, dom)) if isinstance(dom, list) else dom
                    print(f"      {fld_.label[:44]:<45} {str(val)[:46]:<47} DOM={str(dom)[:34]:<35} {a_.source if a_ else '-'}")
            print(f"    GATE: {'SAFE' if r['safe'] else 'NOT SAFE'}"
                  + (f"  ->  SUBMIT: {sub_.get('state', '').upper()} — {sub_.get('detail', '')[:90]}" if sub_ else ""))
            for i in v.get("issues", []):
                if i.get("severity") == "blocker":
                    print(f"    BLOCKER {i['field']}: {i['problem'][:130]}")
            if args.submit:
                out = record(u, token, r, run_id, mode)
                sub_n += out == "submitted"
                print(f"    recorded: {out}")
                if str(sub_.get("state") or "").lower() == "captcha" and plat:
                    try:
                        if _note_submit_captcha(plat, r["meta"].get("company") or token):
                            print(f"    ! {plat}: CAPTCHA at Submit {CAPTCHA_REST_AFTER} times in {CAPTCHA_WINDOW_MIN} min — "
                                  f"{plat} rests {CAPTCHA_REST_HOURS:g} h (all workers)")
                    except Exception as e_:          # never let the bookkeeping stop a batch
                        print(f"    (captcha note skipped: {type(e_).__name__})")
            else:
                out = "filled, not sent (safe)" if r["safe"] else "filled, not sent (not safe)"
            ev.emit("application", n=done, run_id=run_id, **_event_detail(r, u, token, plat, out, started))
            if args.submit and done < args.limit:
                # per job site : each worker serves its own sites, so the spacing is per site
                d = (cfg.get("interJobDelayByPlatform") or {}).get(plat, cfg.get("interJobDelaySeconds", 35)) or 0
                w = d + random.uniform(0, d * 0.6)
                if out != "submitted":         # the spacing protects SUBMITS; after a pause / hold / skip, a short beat
                    w = random.uniform(4, 8)
                print(f"    …pacing {w:.0f}s before the next application")
                ev.emit("pacing", seconds=round(w))
                time.sleep(w)
            break                              # one attempted posting per company per run
    if args.submit:
        print(f"\n{sub_n} submitted of {done} attempted.")
    ev.emit("apply_done", submitted=sub_n, attempted=done, mode=mode)
    try:                     # one readable file per attempt for the recruiter review (export_applications.py)
        import export_applications
        with statelock.held():
            export_applications.main([])
    except Exception as e:
        print(f"  application files not refreshed: {type(e).__name__}: {str(e)[:120]}")


if __name__ == "__main__":
    main()
