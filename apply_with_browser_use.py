#!/usr/bin/env python3
"""
Phase 2 — auto-apply to collected external jobs with browser-use.

Reads external_jobs.json (produced by collect_external_jobs.py) and drives a
browser-use agent to fill out each company's ATS application form. These are
external sites (Workday, Greenhouse, Lever, Ashby, JazzHR, company career
pages), so this NEVER touches LinkedIn and cannot affect your recommendations.

IMPORTANT
- Auto-applying to arbitrary ATS forms is inherently best-effort: every ATS is
  different, many require account creation / SSO / multi-step flows. Default mode
  is FILL-ONLY (it stops before final submit) so you can review. Pass --submit to
  let the agent submit.
- Already-applied jobs are tracked in applied_jobs.json so re-runs skip them.

Setup (run once):
    pip install browser-use
    playwright install chromium
    export OPENAI_API_KEY=...   (or set openaiApiKey in config.yaml)

Run:
    python apply_with_browser_use.py --limit 5            # fill only, review
    python apply_with_browser_use.py --limit 5 --submit   # actually submit
"""
import os
import sys
import csv
import json
import argparse
import asyncio
import random
from datetime import datetime, timedelta

import yaml

# browser-use's import surface has shifted across versions; try the common paths.
_IMPORT_ERR = None
Agent = None
ChatOpenAI = None
ChatAnthropic = None
Browser = None
BrowserProfile = None
Tools = None
ActionResult = None
BrowserSession = None
try:
    from browser_use import Agent
    try:
        from browser_use import Tools, ActionResult  # custom-action registry (0.13+)
    except Exception:
        Tools = ActionResult = None
    try:
        from browser_use import BrowserSession  # for action type hints (optional)
    except Exception:
        BrowserSession = None
    try:
        from browser_use import ChatOpenAI  # newer
    except Exception:
        from browser_use.llm import ChatOpenAI  # older
    try:
        from browser_use import ChatAnthropic  # Claude models for the apply agent
    except Exception:
        try:
            from browser_use.llm import ChatAnthropic
        except Exception:
            ChatAnthropic = None
    try:
        from browser_use import Browser, BrowserProfile  # for real-Chrome-profile mode
    except Exception:
        pass
except Exception as e:  # pragma: no cover - depends on local install
    _IMPORT_ERR = e


def build_browser_kwargs(cfg):
    """Return Agent kwargs to use your REAL Chrome (defeats most ATS anti-bot that
    serves blank pages to fresh automation browsers). Priority:
      1) browserCdpUrl  -> attach to an already-running Chrome (launch it with
         --remote-debugging-port=9222). Uses your live, logged-in session.
      2) browserExecutablePath / browserUserDataDir -> launch your real Chrome+profile
         (Chrome must NOT already be running on that profile).
      3) neither -> default fresh Chromium (current behavior; may be blocked).
    Returns (kwargs_dict, mode_description).
    """
    cdp = cfg.get("browserCdpUrl")
    exe = cfg.get("browserExecutablePath")
    udd = cfg.get("browserUserDataDir")
    pdir = cfg.get("browserProfileDirectory", "Default")
    if cdp and Browser is not None:
        return {"browser": Browser(cdp_url=cdp)}, f"real Chrome via CDP ({cdp})"
    if (exe or udd) and BrowserProfile is not None:
        prof = BrowserProfile(executable_path=exe or None, user_data_dir=udd or None,
                              profile_directory=pdir, channel="chrome", headless=False)
        return {"browser_profile": prof}, f"real Chrome profile (user_data_dir={udd}, profile={pdir})"
    return {}, "default fresh Chromium (may be blocked by ATS anti-bot)"


# --- CDP Chrome lifecycle: keep a throwaway stealth Chrome alive across a LONG run so a single
# run can do 100+ jobs. Chrome dies (~every 20-30 jobs: memory / auto-update); we detect that and
# relaunch, and also recycle proactively every N jobs so it never dies mid-job. -------------------
_DEFAULT_CDP_PROFILE = os.path.expanduser("~/.cache/job-pipeline-chrome")
_DEFAULT_CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def _cdp_alive(cdp_url):
    try:
        import requests
        requests.get(cdp_url.rstrip("/") + "/json/version", timeout=3)
        return True
    except Exception:
        return False


def _launch_cdp_chrome(cfg, kill_first=True):
    """(Re)launch the throwaway stealth Chrome used for CDP mode. Returns True once CDP is up."""
    import subprocess
    import time as _t
    cdp = cfg.get("browserCdpUrl") or "http://localhost:9222"
    port = cdp.rsplit(":", 1)[-1].split("/")[0]
    binary = cfg.get("cdpChromeBinary") or _DEFAULT_CHROME_BIN
    profile = os.path.expanduser(cfg.get("cdpChromeProfile") or _DEFAULT_CDP_PROFILE)
    if kill_first:
        subprocess.run(["pkill", "-f", profile], capture_output=True)
        _t.sleep(3)
    # a Chrome killed hard leaves SingletonLock -> "<host>-<pid>" behind; every relaunch then hands
    # itself to that dead instance and CDP never comes up (port 9351 sat in a relaunch loop). A lock whose pid is
    # gone is removed; a live one is left alone.
    lock = os.path.join(profile, "SingletonLock")
    try:
        os.kill(int(os.readlink(lock).rsplit("-", 1)[-1]), 0)
    except ProcessLookupError:
        for f_ in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            try:
                os.remove(os.path.join(profile, f_))
            except OSError:
                pass
    except (OSError, ValueError):
        pass
    subprocess.Popen(
        [binary, f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
         "--remote-allow-origins=*", "--disable-blink-features=AutomationControlled",
         "--disable-infobars", "--no-first-run", "--no-default-browser-check",
         "--disable-features=Translate", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(25):
        _t.sleep(1)
        if _cdp_alive(cdp):
            return True
    return False


def ensure_cdp_chrome(cfg, job_index):
    """Before a job: relaunch Chrome if it's dead, or proactively recycle it every
    cdpRecycleEvery jobs. Only acts in CDP mode with cdpAutoRelaunch enabled."""
    if not (cfg.get("browserCdpUrl") and cfg.get("cdpAutoRelaunch")):
        return
    recycle = cfg.get("cdpRecycleEvery", 0) or 0
    proactive = recycle and job_index > 1 and (job_index - 1) % recycle == 0
    if proactive or not _cdp_alive(cfg["browserCdpUrl"]):
        why = "recycle" if proactive else "down — relaunching"
        print(f"    [chrome] {why} (before job {job_index})")
        if not _launch_cdp_chrome(cfg):
            print("    [chrome] ! relaunch did not bring CDP up; job may error")


def _looks_like_code(tok):
    """A real one-time code, not an ordinary word. Greenhouse codes are 8 mixed-case
    alphanumerics with no digits (e.g. 'JTaniXNE'), so length alone is not enough."""
    if not (6 <= len(tok) <= 10):
        return False
    has_digit = any(c.isdigit() for c in tok)
    mixed_case = any(c.islower() for c in tok) and any(c.isupper() for c in tok)
    return has_digit or mixed_case


def _imap_fetch_verification_code(host, address, password, max_age_minutes=20, company=None, since=None):
    """Fetch the most recent ATS verification code from the inbox. Returns the code or None.

    Three things this gets right that the original did not:
      1. Strips HTML before matching. The original searched raw markup, so
         "...into the security code field on your application: JTaniXNE" matched the word
         *field* rather than the code.
      2. Captures case-sensitively with a validator. The old pattern was [A-Z0-9]{5,8} under
         re.I, which matches ordinary lowercase words; real codes are mixed-case (JTaniXNE).
      3. Only accepts a RECENT email. The inbox holds 23+ old 'Security code' mails; replaying
         a stale code would fail the form. Anything older than max_age_minutes is ignored.
    """
    import imaplib
    import email as _email
    from email.utils import parsedate_to_datetime
    import re as _re
    import html as _html
    from datetime import datetime, timezone, timedelta

    def _plain(msg):
        parts = []
        for p in (msg.walk() if msg.is_multipart() else [msg]):
            if p.get_content_type() in ("text/plain", "text/html"):
                try:
                    parts.append(p.get_payload(decode=True).decode(
                        p.get_content_charset() or "utf-8", "ignore"))
                except Exception:
                    pass
        txt = _html.unescape(_re.sub(r"<[^>]+>", " ", " ".join(parts)))
        return _re.sub(r"\s+", " ", txt).strip()

    # Most specific anchor first (Greenhouse's exact wording), then looser ones.
    PATTERNS = [
        _re.compile(r"code into the security code field on your application:\s*([A-Za-z0-9]{6,10})\b"),
        _re.compile(r"(?i:security code|verification code|authentication code|one[- ]?time code|passcode)"
                    r"[^A-Za-z0-9]{0,40}([A-Za-z0-9]{6,10})\b"),
        _re.compile(r"(?i:enter|use|paste)[^.]{0,40}?\b([A-Za-z0-9]{8})\b"),
    ]
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)
    # `since`: only codes that arrived AFTER this submit. The inbox holds 23+ old "Security code"
    # mails (extend's JTaniXNE among them); replaying one fails the form. 60s allowance for clock skew.
    if since is not None:
        s_ = since if since.tzinfo else since.replace(tzinfo=timezone.utc)
        cutoff = max(cutoff, s_ - timedelta(seconds=60))
    # `company`: consecutive gated submits each get their own code. Matching the company in the
    # subject ("Security code for your application to Extend") stops Warp being handed Cresta's code.
    co_rx = _re.compile(_re.escape(company), _re.I) if company else None
    M = imaplib.IMAP4_SSL(host)
    try:
        M.login(address, password)
        M.select("INBOX")
        _typ, data = M.search(None, "ALL")
        for i in reversed(data[0].split()[-25:]):          # newest first
            _typ, md = M.fetch(i, "(RFC822)")
            if not md or not md[0]:
                continue
            msg = _email.message_from_bytes(md[0][1])
            hay = f"{msg.get('Subject','')} {msg.get('From','')}"
            # SmartRecruiters e-mails an "authentication code"; the company may be named in the sender
            if not _re.search(r"greenhouse|smartrecruiters|verif|security code|authentication code|one[- ]?time|passcode",
                              hay, _re.I):
                continue
            if co_rx and not co_rx.search(hay):
                continue
            try:                                            # ignore stale codes
                if parsedate_to_datetime(msg.get("Date")) < cutoff:
                    continue
            except Exception:
                pass
            text = f"{msg.get('Subject','')} {_plain(msg)}"
            for pat in PATTERNS:
                m = pat.search(text)
                if m and _looks_like_code(m.group(1)):
                    return m.group(1)
        return None
    finally:
        try:
            M.logout()
        except Exception:
            pass


def build_upload_tools(resume_path, cover_letter_path=None, outdir="./", email_cfg=None,
                       identity=None):
    """Return a browser-use Tools registry exposing `upload_file_direct` (CDP file upload)
    and `flag_uncertain_answer` (log a question the agent isn't confident about, so a human
    can review it instead of the model hallucinating an answer).

    WHY: modern ATS forms (Greenhouse/Lever/Ashby/SmartRecruiters) render the resume
    input as `visually-hidden` and expose only an 'Attach' button that opens a NATIVE
    OS file dialog. browser-use only indexes visible elements, so the agent can neither
    see the input nor drive the OS dialog — it burns dozens of steps and fails. Setting
    files straight on the input node is deterministic, instant, and needs no click.
    Returns None if Tools/ActionResult are unavailable (older browser-use)."""
    if Tools is None or ActionResult is None:
        return None
    resume_abs = os.path.abspath(resume_path) if resume_path else None
    cover_abs = os.path.abspath(cover_letter_path) if cover_letter_path else None
    tools = Tools()

    _SELECT_JS = r"""(() => {
      const want = "%s";
      const inputs = [...document.querySelectorAll('input[type=file]')];
      if (!inputs.length) return null;
      const sig = i => ((i.id||'')+' '+(i.name||'')+' '+(i.getAttribute('aria-label')||'')+' '+
                        (i.closest('[aria-labelledby]')?(document.getElementById(i.closest('[aria-labelledby]').getAttribute('aria-labelledby'))||{}).textContent||'':'')).toLowerCase();
      const isCover = i => /cover/.test(sig(i));
      if (want === 'cover_letter') { const c = inputs.find(isCover); return c || null; }
      const noncover = inputs.filter(i => !isCover(i));
      const pool = noncover.length ? noncover : inputs;
      return pool.find(i => /resume|cv/.test(sig(i))) || pool[0];
    })()"""

    _VERIFY_JS = r"""(() => {
      const err = [...document.querySelectorAll('[class*=error],[id*=error]')]
        .some(e => /resume|cv|required/i.test(e.textContent||'') && e.offsetParent);
      const name = [...document.querySelectorAll('*')].map(e=>e.textContent||'')
        .find(t => /\.(pdf|docx?|rtf|txt)\b/i.test(t) && t.length < 80) || '';
      return JSON.stringify({residualError: err, shownName: name.trim().slice(0,60)});
    })()"""

    @tools.action(
        "Attach the candidate's resume/CV (or cover letter) by writing the file DIRECTLY "
        "into the correct hidden file input. ALWAYS use this to upload files. NEVER click an "
        "'Attach'/'Upload'/'Drag and drop' control — those open a native OS dialog you cannot "
        "operate. Pass field='resume' (default) or field='cover_letter'."
    )
    async def upload_file_direct(field: str = "resume", browser_session=None):
        path = cover_abs if field == "cover_letter" else resume_abs
        if not path or not os.path.exists(path):
            return ActionResult(error=f"No {field} file configured/available to upload.")
        try:
            cdp = await browser_session.get_or_create_cdp_session()
            client, sid = cdp.cdp_client, cdp.session_id
            try:
                await client.send.DOM.enable(session_id=sid)
            except Exception:
                pass
            r = await client.send.Runtime.evaluate(
                params={"expression": _SELECT_JS % field, "returnByValue": False}, session_id=sid)
            obj = (r or {}).get("result", {}).get("objectId")
            if not obj:
                return ActionResult(error=(
                    f"No file <input> for '{field}' found yet. Wait for the form to fully load "
                    "(the input can be hidden but must exist), then call upload_file_direct again."))
            await client.send.DOM.setFileInputFiles(
                params={"files": [path], "objectId": obj}, session_id=sid)
            try:
                await client.send.Runtime.releaseObject(params={"objectId": obj}, session_id=sid)
            except Exception:
                pass
            check = ""
            try:
                v = await client.send.Runtime.evaluate(
                    params={"expression": _VERIFY_JS, "returnByValue": True}, session_id=sid)
                check = v.get("result", {}).get("value", "") or ""
            except Exception:
                pass
            msg = f"Attached {field} ({os.path.basename(path)}) directly to its file input via CDP. {check}"
            return ActionResult(
                extracted_content=msg,
                long_term_memory=f"{field} uploaded via upload_file_direct (Attach button bypassed).")
        except Exception as e:
            return ActionResult(error=f"upload_file_direct failed: {type(e).__name__}: {e}")

    # ---- deterministic fast-path -------------------------------------------------------
    # Cost is linear in agent steps (~$0.051/step measured over 86 jobs), and ~8-10 of the ~26
    # steps on a Greenhouse form are the agent typing the SAME identity values one field at a
    # time. Writing them straight into the inputs collapses that into ONE step. Deliberately
    # conservative: only plain text/email/tel inputs matching a known label, never selects,
    # radios, checkboxes, textareas, file or password inputs, never a field that already has a
    # value, and never location/city (those are autocomplete widgets that need real interaction).
    _FILL_JS = r"""((vals) => {
      const setNative = (el, v) => {
        const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement : HTMLInputElement;
        const setter = Object.getOwnPropertyDescriptor(proto.prototype, 'value').set;
        setter.call(el, v);                                   // React tracks its own value
        el.dispatchEvent(new Event('input',  {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
      };
      const labelOf = (el) => {
        let t = (el.getAttribute('aria-label')||'') + ' ' + (el.name||'') + ' ' + (el.id||'') +
                ' ' + (el.placeholder||'');
        if (el.id) { const l = document.querySelector('label[for="'+CSS.escape(el.id)+'"]');
                     if (l) t += ' ' + l.textContent; }
        const wrap = el.closest('label'); if (wrap) t += ' ' + wrap.textContent;
        return t.toLowerCase();
      };
      const RULES = [
        ['first_name', /first[\s_-]*name|given[\s_-]*name/],
        ['last_name',  /last[\s_-]*name|family[\s_-]*name|surname/],
        ['full_name',  /^[^a-z]*name[^a-z]*$|full[\s_-]*name|your[\s_-]*name/],
        ['email',      /e-?mail/],
        ['phone',      /phone|mobile|telephone/],
        ['linkedin',   /linked ?in/],
        ['website',    /website|portfolio|github|personal[\s_-]*site/],
      ];
      const filled = [], skipped = [];
      const inputs = [...document.querySelectorAll('input')].filter(el => {
        const ty = (el.type||'text').toLowerCase();
        if (['file','password','checkbox','radio','submit','button','hidden','range'].includes(ty)) return false;
        if (el.disabled || el.readOnly) return false;
        if (!el.offsetParent && el.type !== 'hidden') return false;   // must be visible
        return true;
      });
      for (const el of inputs) {
        if ((el.value||'').trim()) { continue; }                      // never overwrite
        const lab = labelOf(el);
        if (/location|city|address|state|country|zip|postal/.test(lab)) { skipped.push('location-like'); continue; }
        const hit = RULES.find(([k, re]) => re.test(lab));
        if (!hit) continue;
        const v = vals[hit[0]];
        if (!v) continue;
        setNative(el, v);
        filled.push(hit[0]);
      }
      return JSON.stringify({filled, skipped_location: skipped.length});
    })(%s)"""

    _ident = identity or {}

    if _ident:
        @tools.action(
            "Fill the candidate's STANDARD IDENTITY fields (first name, last name, full name, "
            "email, phone, LinkedIn, website/GitHub) in a SINGLE step by writing directly into "
            "the matching inputs. Call this ONCE as soon as the application form is visible, "
            "BEFORE typing any field yourself — it replaces ~8 separate typing steps. It never "
            "overwrites a field that already has a value and never touches location/city, "
            "dropdowns or checkboxes. It returns exactly which fields it filled; fill everything "
            "it did NOT fill in the normal way."
        )
        async def fill_standard_fields(browser_session=None):
            try:
                cdp = await browser_session.get_or_create_cdp_session()
                r = await cdp.cdp_client.send.Runtime.evaluate(
                    params={"expression": _FILL_JS % json.dumps(_ident), "returnByValue": True},
                    session_id=cdp.session_id)
                out = (r or {}).get("result", {}).get("value", "") or "{}"
                info = json.loads(out)
                names = info.get("filled") or []
                if not names:
                    return ActionResult(extracted_content=(
                        "fill_standard_fields matched no empty identity inputs (the form may use "
                        "custom widgets, or the fields are already filled). Fill them normally."))
                return ActionResult(
                    extracted_content=f"Filled {len(names)} identity fields directly: {', '.join(names)}. "
                                      "Do NOT re-type these; continue with the remaining fields.",
                    long_term_memory=f"Identity fields auto-filled: {', '.join(names)}.")
            except Exception as e:
                return ActionResult(error=f"fill_standard_fields failed: {type(e).__name__}: {e}")

    uncertain_path = os.path.join(outdir, UNCERTAIN_FILE)

    @tools.action(
        "Log a form question you are NOT confident about — when the answer cannot be derived "
        "from the candidate details. ALWAYS call this instead of guessing or inventing an answer "
        "(never fabricate employment history, credentials, dates, or facts). Pass the exact "
        "question text, the answer you entered (or 'left blank'), and why you were unsure. The "
        "entry is saved for a human to review and correct later."
    )
    async def flag_uncertain_answer(question: str, answer_given: str = "", reason_unsure: str = "",
                                    browser_session=None):
        url = ""
        try:
            cdp = await browser_session.get_or_create_cdp_session()
            r = await cdp.cdp_client.send.Runtime.evaluate(
                params={"expression": "location.href", "returnByValue": True}, session_id=cdp.session_id)
            url = r.get("result", {}).get("result", {}).get("value", "") or ""
        except Exception:
            pass
        rec = {"timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "url": url,
               "question": (question or "").strip()[:400],
               "answer_given": (answer_given or "").strip()[:200],
               "reason_unsure": (reason_unsure or "").strip()[:300]}
        try:
            existing = []
            if os.path.exists(uncertain_path):
                with open(uncertain_path, "r", encoding="utf-8") as f:
                    existing = json.load(f)
            existing.append(rec)
            with open(uncertain_path, "w", encoding="utf-8") as f:
                json.dump(existing, f, indent=2, ensure_ascii=False)
        except Exception as e:
            return ActionResult(error=f"could not log uncertain question: {e}")
        return ActionResult(
            extracted_content=f"Logged for human review: {rec['question'][:70]}",
            long_term_memory="Uncertain question logged (not fabricated).")

    # Email-gate action — only registered when inbox IMAP creds are configured. Lets the agent
    # pass ATS "we emailed you an 8-char code" walls (Greenhouse) fully autonomously.
    _ec = email_cfg or {}
    if _ec.get("address") and _ec.get("password"):
        _host = _ec.get("host") or "imap.gmail.com"
        _addr, _pw = _ec["address"], _ec["password"]

        @tools.action(
            "Fetch the most recent email verification / security code from the candidate's inbox "
            "(e.g. the 8-char code Greenhouse emails at submit). Call this ONLY when the form is "
            "blocked waiting for an emailed code, then type the returned code into the code field "
            "and submit. It retries for ~30s to let the email arrive."
        )
        async def fetch_email_code(browser_session=None):
            for _ in range(6):  # ~30s of retries while the email lands
                try:
                    code = await asyncio.to_thread(_imap_fetch_verification_code, _host, _addr, _pw)
                except Exception as e:
                    return ActionResult(error=f"fetch_email_code failed: {type(e).__name__}: {e}")
                if code:
                    return ActionResult(
                        extracted_content=f"Verification code from email: {code}",
                        long_term_memory=f"Fetched email verification code {code}; type it into the code field and submit.")
                await asyncio.sleep(5)
            return ActionResult(error="No verification code found in the inbox after ~30s — it may not have "
                                      "arrived yet, or the wrong inbox is configured.")

    return tools


def load_config(path="config.yaml"):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def read_resume_text(cfg):
    # Prefer a .txt resume (textResume); fall back to extracting text from the
    # uploaded PDF (uploads.resume) so the profile still carries the candidate's
    # background even when textResume isn't set. Mirrors ai_fit's behavior.
    text_path = cfg.get("textResume")
    if text_path and os.path.exists(text_path):
        try:
            with open(text_path, "r", encoding="utf-8") as f:
                return f.read()
        except Exception:
            pass
    pdf_path = (cfg.get("uploads", {}) or {}).get("resume")
    if pdf_path and os.path.exists(pdf_path):
        try:
            from pypdf import PdfReader
            return "\n".join((p.extract_text() or "") for p in PdfReader(pdf_path).pages)
        except Exception:
            pass
    return ""


# Fields that MUST be real (not blank/zero/placeholder) before we fill live forms.
_PLACEHOLDER_MARKERS = ("yourhandle", "/path/to/", "your_resume", "example.com", "changeme", "todo")


def _looks_missing(val, *, zero_bad=False):
    """True if a value is blank, a known placeholder, or (when zero_bad) <= 0."""
    if val is None:
        return True
    s = str(val).strip()
    if not s or s.lower() in ("n/a", "none", "not specified"):
        return True
    if any(m in s.lower() for m in _PLACEHOLDER_MARKERS):
        return True
    if zero_bad:
        try:
            return float(s.replace(",", "")) <= 0
        except ValueError:
            return False
    return False


def validate_candidate(cfg):
    """Guard against filling live application forms with junk (comp=0, a
    'yourhandle' GitHub link, a missing resume). Missing/placeholder values are
    prompted for when running interactively, or cause a hard fail otherwise."""
    pi = cfg.setdefault("personalInfo", {})
    exp = cfg.setdefault("experience", {})
    checks = [  # (label, getter, setter, zero_bad)
        ("First name", lambda: pi.get("First Name"), lambda v: pi.__setitem__("First Name", v), False),
        ("Last name", lambda: pi.get("Last Name"), lambda v: pi.__setitem__("Last Name", v), False),
        ("Email", lambda: cfg.get("email"), lambda v: cfg.__setitem__("email", v), False),
        ("Phone number", lambda: pi.get("Mobile Phone Number"), lambda v: pi.__setitem__("Mobile Phone Number", v), False),
        ("City", lambda: pi.get("City"), lambda v: pi.__setitem__("City", v), False),
        ("GitHub/portfolio URL", lambda: pi.get("Website"), lambda v: pi.__setitem__("Website", v), False),
        ("Total years of experience", lambda: exp.get("totalYearsExperience"), lambda v: exp.__setitem__("totalYearsExperience", v), True),
        ("Current compensation", lambda: exp.get("currentCompensation") or cfg.get("currentSalary"), lambda v: exp.__setitem__("currentCompensation", v), True),
        ("Expected compensation", lambda: exp.get("expectedCompensation") or cfg.get("salaryMinimum"), lambda v: exp.__setitem__("expectedCompensation", v), True),
    ]
    problems = []
    interactive = sys.stdin.isatty()
    for label, get, setv, zero_bad in checks:
        if _looks_missing(get(), zero_bad=zero_bad):
            if interactive:
                v = input(f"  ! Missing/placeholder: {label}. Enter value (blank to abort): ").strip()
                if v:
                    setv(v)
                else:
                    problems.append(label)
            else:
                problems.append(label)
    resume_path = (cfg.get("uploads", {}) or {}).get("resume")
    if not (resume_path and os.path.exists(resume_path)):
        if interactive:
            v = input(f"  ! Resume not found ({resume_path}). Enter a valid resume path (blank to abort): ").strip()
            if v and os.path.exists(v):
                cfg.setdefault("uploads", {})["resume"] = v
            else:
                problems.append("uploads.resume (existing file)")
        else:
            problems.append(f"uploads.resume (no file at {resume_path})")
    if problems:
        print("\nERROR: refusing to apply — important candidate data is missing or placeholder:")
        for p in problems:
            print(f"   - {p}")
        print("Fix these in config.yaml, or run in an interactive terminal to be prompted.")
        sys.exit(2)
    return cfg


def _where_line(cfg):
    """Where the candidate works: remote-only (the original wording) or on-site / hybrid in chosen cities (prefs.py)."""
    import prefs
    if not prefs.remote_only(cfg):
        return (f"Work mode: {prefs.label(cfg)}, India. WILL work from the office (on-site / hybrid / in-person: Yes) in "
                f"{' or '.join(c.title() for c in prefs.cities(cfg))}; will NOT relocate to any other city or country.")
    return ("Willing to relocate: Yes" if cfg.get("willingToRelocate", True) else
            "Willing to relocate: NO — works remotely from India only and will NOT relocate, even if the "
            "company offers visa sponsorship. Answer relocation, 'will you be based in <country>' and "
            "in-office/hybrid questions accordingly.")


def _current_pay_line(exp, cur_comp):
    """the profile said "Current compensation (annual): 1600000" (the BASE only), so the verifier blocked
    Stoneforge's correct base + variable CTC answer as a contradiction. Spell out the split."""
    try:
        base = int(exp.get("currentCompensation") or 0)
        var = int(exp.get("currentCompensationVariable") or 0)
        esop = int(exp.get("currentCompensationESOP") or 0)
    except (TypeError, ValueError):
        base = var = esop = 0
    if not base or not (var or esop):
        return f"Current compensation (annual): {cur_comp}"
    line = (f"Current compensation (annual, INR): fixed/base {base:,} + variable {var:,} = cash CTC {base + var:,}"
            if var else f"Current compensation (annual, INR): fixed/base {base:,}")
    if esop:
        line += (f"; plus equity about {esop:,} a year (stock options, estimated) — total about {base + var + esop:,}. "
                 f"A CTC / total-pay question is answered with the cash CTC; equity only when asked")
    return line


def build_candidate_profile(cfg):
    """Compact candidate profile string used to fill application forms."""
    pi = cfg.get("personalInfo", {}) or {}
    eeo = cfg.get("eeo", {}) or {}
    exp = cfg.get("experience", {}) or {}
    # Compensation: prefer the explicit experience fields, fall back to the
    # top-level currentSalary / salaryMinimum so a value set in either place works.
    cur_comp = exp.get("currentCompensation") or cfg.get("currentSalary") or "N/A"
    exp_comp = exp.get("expectedCompensation") or cfg.get("salaryMinimum") or "N/A"
    locs = ", ".join(cfg.get("locations", []) or []) or "N/A"
    notice_days = cfg.get("noticePeriod", 30) or 30
    # the candidate's answer the candidate can start immediately; notice period 14 days (the profile still said "30 days from
    # today" until next to the rules' "I can start immediately")
    start_in = 1 if cfg.get("startImmediately") else int(notice_days)
    start_date = (datetime.now() + timedelta(days=start_in)).strftime("%Y-%m-%d")
    parts = [
        f"Name: {pi.get('Full Name') or (pi.get('First Name', '') + ' ' + pi.get('Last Name', ''))}".strip()
        + (f" (first name {pi.get('First Name')})" if pi.get('Full Name') and pi.get('First Name') else ""),
        (f"Startup experience: the candidate's only startup is the candidate's current employer, {(cfg.get('employment') or {}).get('company', '')}, "
         f"a {(cfg.get('employment') or {})['stage']}-stage startup (the candidate's answer)"
         if (cfg.get('employment') or {}).get('stage') else ""),
        f"Email: {cfg.get('email', '')}",
        f"Phone: {pi.get('Phone Country Code', '')} {pi.get('Mobile Phone Number', '')}".strip(),
        f"Location: {pi.get('City', '')}, {pi.get('State', '')}, {pi.get('Zip', '')}".strip(", "),
        f"Street: {pi.get('Street address', '')}",
        f"LinkedIn: {pi.get('Linkedin', '')}",
        f"Website/GitHub: {pi.get('Website', '')}",
        f"Total years of experience: {exp.get('totalYearsExperience', 'N/A')}",
        _current_pay_line(exp, cur_comp),
        (f"Expected compensation (annual): CTC INR {int(exp_comp) / 100000:g} lakh ({int(exp_comp) / 100000:g} LPA), base / "
         f"fixed INR {int(exp['expectedCompensationBase']) / 100000:g} lakh; "
         f"an expected salary / CTC question gets the CTC, a base / fixed question the base"
         if exp.get("expectedCompensationBase") and str(exp_comp).isdigit() else f"Expected compensation (annual): {exp_comp}"),
        f"Notice period: {notice_days} days",
        f"Earliest start date / available from (use this for any 'when can you start' or date-picker "
        f"field): {start_date}  " + ("(the candidate can start IMMEDIATELY; the candidate has not resigned)" if cfg.get("startImmediately")
                                       else f"({notice_days} days from today)"),
        f"Open to work locations: {locs}",
        # the candidate's answer the grader called "No" to Swiftstack's / Arista's relatives questions unsupported
        *(["Relatives / close personal relationships at the companies the candidate applies to, their customers, or government "
           "bodies over them: none. Owner of / investor in / affiliated with a company that does business with them: "
           "no. (The candidate's answer: 'No' is true for these questions in general.)"]
          if cfg.get("noTiesToEmployers") else []),
        # Config-driven (was hardcoded "Yes"). Candidate decided remote from India only.
        _where_line(cfg),
        # Visa is CONDITIONAL on the job's country — answer per the role being applied to:
        "Work authorization: Indian citizen, authorized to work in India with NO sponsorship. "
        "VISA SPONSORSHIP REQUIRED for roles based in ANY country other than India — for a US-based, "
        "US-remote, or any non-India role answer YES (needs sponsorship / not currently authorized "
        "there); ONLY for India-based roles answer No.",
        f"Work authorization / citizenship: {eeo.get('citizenship', 'India')}",
        f"Gender: {eeo.get('gender', 'Prefer not to say')}",
        # Race/ethnicity: pass the self-identified value through, with explicit rules. Without
        # this the question was unanswerable from the profile and a weaker model fabricated a
        # US EEO category from the candidate's name. "Indian" (South Asian) does NOT map to
        # "American Indian or Alaska Native", which means Indigenous peoples of the Americas —
        # selecting that would be a false statement on a legally-meaningful form.
        (f"Race / ethnicity (self-identified by the candidate): {eeo.get('race')}"
         + (f" — specifically {', '.join(eeo.get('ethnicities'))}" if eeo.get('ethnicities') else "")
         if eeo.get('race') else "Race / ethnicity: NOT specified by the candidate"),
        "RACE/ETHNICITY RULES (strict): use ONLY the self-identification above — pick the matching "
        "option (e.g. 'Asian', 'South Asian', 'Asian Indian', 'Asian (Not Hispanic or Latino)'); "
        "Hispanic/Latino: No. If no option matches, choose 'I prefer not to say' / 'Decline to "
        "self-identify'. Never select 'American Indian or Alaska Native' — that category refers to "
        "Indigenous peoples of the Americas, not India.",
        (f"Transgender: {eeo.get('transgender')}" if eeo.get('transgender') else ""),
        (f"Sexual orientation: {eeo.get('sexualOrientation')}" if eeo.get('sexualOrientation')
         else "Sexual orientation: NOT provided — always answer 'prefer not to say' / decline"),
        f"Veteran status: {eeo.get('veteran', 'No')}",
        f"Disability status: {eeo.get('disability', 'No')}",
        # the verifier flagged a stated GPA as "not in the profile" — it lived only in config
        (f"University GPA: {cfg.get('universityGpa')} / 10 (CGPA, Indian 10-point scale)" if cfg.get("universityGpa") else ""),
        (f"Education: {(cfg.get('education') or {}).get('degree', '')} in {(cfg.get('education') or {}).get('discipline', '')}, "
         f"{(cfg.get('education') or {}).get('school', '')} ({(cfg.get('education') or {}).get('startMonth', '')} "
         f"{(cfg.get('education') or {}).get('startYear', '')} - {(cfg.get('education') or {}).get('endMonth', '')} "
         f"{(cfg.get('education') or {}).get('endYear', '')})".replace("( ", "(").replace("-  ", "- ")
         if cfg.get("education") else ""),
    ]
    resume = read_resume_text(cfg)
    extra = (cfg.get("additionalContext") or "").strip()
    profile = "\n".join(p for p in parts if p and not p.endswith(": "))
    if extra:
        profile += ("\n\nADDITIONAL SKILLS/EXPERIENCE (authoritative — the candidate HAS these; "
                    "use them when answering skill/experience questions):\n" + extra)
    if resume:
        profile += "\n\nRESUME:\n" + resume
    return profile


def detect_ats(url):
    """Best-effort ATS/platform id from the apply URL, used to tailor the task steps."""
    u = (url or "").lower()
    pairs = [
        ("workday", ("myworkdayjobs", "workday")),
        ("taleo", ("taleo",)),
        ("oracle", ("oraclecloud", "fa.ocs", "/hcmui/")),
        ("successfactors", ("successfactors", "sapsf", "jobs.sap")),
        ("icims", ("icims",)),
        ("amazon", ("amazon.jobs", "amazon.com/jobs")),
        ("greenhouse", ("greenhouse.io", "boards.greenhouse", "grnh.se")),
        ("lever", ("lever.co",)),
        ("ashby", ("ashbyhq",)),
        ("smartrecruiters", ("smartrecruiters",)),
        ("workable", ("workable.com",)),
        ("bamboohr", ("bamboohr",)),
        ("accenture", ("accenture.com",)),
    ]
    for name, needles in pairs:
        if any(n in u for n in needles):
            return name
    return "generic"


# Per-platform guidance. The enterprise ATS (Workday/Taleo/Oracle/SuccessFactors/
# iCIMS/Amazon) are multi-step and account-gated — they usually only render for a
# real, logged-in browser (set browserCdpUrl), and a human must clear account /
# CAPTCHA / email-verification gates. The public ATS (Greenhouse/Lever/Ashby/...)
# are single-page and need no account.
ATS_PLAYBOOKS = {
    "workday": ("Workday (multi-step wizard, account-gated). Click Apply, then prefer "
                "'Autofill with Resume' and upload the resume. If sign-in/registration is "
                "required, register with the candidate email + provided password. Pages go "
                "My Information -> My Experience -> Application Questions -> Voluntary "
                "Disclosures -> Review; click 'Save and Continue' between pages."),
    "taleo": ("Taleo (multi-step, usually needs a candidate profile). Sign in or register with "
              "the provided password, then step through the numbered tabs."),
    "oracle": ("Oracle Recruiting Cloud (multi-step). Use 'Upload Resume' to auto-populate, then "
               "step through the pages."),
    "successfactors": ("SAP SuccessFactors (account-gated, multi-step). Register/sign-in with the "
                       "provided password, then step through the pages."),
    "icims": ("iCIMS (often account-gated). Upload the resume to auto-fill, then step through."),
    "amazon": ("amazon.jobs requires an Amazon candidate sign-in. If not already signed in, STOP and "
               "report 'needs Amazon sign-in' — do not create or verify an account autonomously."),
    "greenhouse": ("Greenhouse — single-page form, NO account needed. The resume input is visually "
                   "hidden behind an 'Attach' button; do NOT click it — call upload_file_direct to "
                   "attach the resume. Fill all fields. If after clicking Submit it asks for an emailed "
                   "verification/security code, call fetch_email_code (if available), type the returned "
                   "code into the code field(s), and submit again to finish."),
    "lever": ("Lever — single-page form, NO account needed. Use upload_file_direct for the resume "
              "(do not click the upload button). Fill all fields."),
    "ashby": ("Ashby — single-page form, NO account needed. Use upload_file_direct for the resume "
              "(do not click the upload button). Fill all fields."),
    "smartrecruiters": ("SmartRecruiters — mostly single-page. Use upload_file_direct for the resume; "
                        "may also offer resume autofill. Fill all fields."),
    "workable": ("Workable — single-page form, no account needed. Fill all fields and upload the resume."),
    "bamboohr": ("BambooHR — single-page form, no account needed. Fill all fields and upload the resume."),
    "accenture": ("Accenture careers — heavy bot protection and account required. If you see a bot wall or "
                  "forced sign-in, STOP and report 'blocked: needs human / real Chrome'."),
}


def build_task_prompt(job, profile, resume_path, submit, account_password=None,
                      profile_in_system=False):
    ats = detect_ats(job.get("external_apply_url"))
    playbook = ATS_PLAYBOOKS.get(ats)
    submit_instr = (
        "Complete and SUBMIT the application. Do NOT call done while the Submit button is still "
        "unclicked or a submission is pending — always click the final Submit and wait for the "
        "success/confirmation (thank-you) page before finishing. If a required field (e.g. a location "
        "autocomplete) resists normal typing, set it, re-verify it stuck, THEN click Submit. If it asks "
        "for an EMAILED verification/security code, call fetch_email_code and enter the returned code "
        "before giving up. If the submission is 'flagged as possible spam' or similar, WAIT ~8 seconds "
        "(use the wait action) then click Submit again — retry up to 2 times, as it often clears. Only "
        "stop early if blocked by a wall you genuinely cannot pass (login/CAPTCHA, or spam-flag after 2 retries)."
        if submit else
        "Fill in every field accurately but DO NOT click the final submit button — "
        "stop once the form is fully filled and report what remains."
    )
    steps = [
        f"Confirm the current tab is showing THIS job's application page ({job.get('external_apply_url')}). "
        "If it shows a different company, a leftover/verification page, or a blank tab, navigate to that "
        "Apply URL once. Then click the apply button (if present) to reveal the form — in the SAME tab.",
        "Fill the form using the candidate details below. For unknown/optional questions, choose "
        "reasonable, honest defaults; never invent credentials or fabricate answers.",
    ]
    if resume_path:
        steps.append(
            "To attach the resume/CV, CALL THE ACTION `upload_file_direct` with field='resume' "
            "(and field='cover_letter' only if a cover-letter upload is offered). Do this INSTEAD "
            "of clicking any 'Attach', 'Upload', or 'Drag and drop' control — those open a native OS "
            "file dialog you cannot operate. The resume input is usually visually hidden; "
            "upload_file_direct locates and fills it directly. After it runs, confirm the filename "
            "appears and any 'Resume/CV is required' error is gone before continuing.")
    steps.append(submit_instr)
    steps_block = "\n".join(f"{i}. {s}" for i, s in enumerate(steps, 1))

    playbook_block = f"\nPLATFORM PLAYBOOK — {ats}:\n{playbook}\n" if playbook else ""
    pw_block = ""
    if account_password:
        pw_block = ("\nACCOUNT CREATION: If (and ONLY if) the site requires an account to apply, "
                    f"register using the candidate email and this password: {account_password}. "
                    "Report any account you create in your final answer. Do NOT solve CAPTCHAs or "
                    "click email-verification links yourself.\n")
    # The candidate profile (~2.2k tokens: résumé, contact details, additionalContext) is
    # IDENTICAL for every job and every step, but browser-use puts the task inside the user
    # message whose only cache breakpoint sits AFTER the ever-changing DOM — so it is re-billed
    # at full input rate on every step. Measured: 71% of total spend is uncached input.
    # profile_in_system moves it into the SystemMessage, which browser-use marks cache=True,
    # dropping it to the 0.1x cache-read rate.
    if profile_in_system:
        details_block = ("Candidate details (name, contact, résumé, work authorisation, "
                         "compensation, EEO answers) are given in your SYSTEM INSTRUCTIONS above. "
                         "Use them as the sole source of truth for every field.")
    else:
        details_block = f"Candidate details:\n{profile}"
    return f"""You are applying to a job on the company's application site.

Job: {job.get('title')} at {job.get('company')}
Apply URL: {job.get('external_apply_url')}

CRITICAL EFFICIENCY RULES (follow strictly):
- Work in ONE tab. NEVER open a new tab. NEVER duplicate the page.
- The Apply URL above may already be open. VERIFY it: if the tab shows a different company, a
  leftover page from another application, or a blank tab, navigate to the Apply URL ONCE. Do not
  re-navigate repeatedly once the correct page is loaded.
- The page may render slowly: first WAIT for it to load and scroll to reveal content
  before concluding it is empty. Give it a few seconds in the SAME tab.
- If you hit a bot/CAPTCHA wall, SSO, or a login you cannot pass, STOP: call done with
  success=false and a one-line reason (e.g. 'blocked: bot wall', 'needs human login') so a
  human can take over in the browser. Never loop and never open a new tab.
- FILE UPLOADS: NEVER click 'Attach', 'Upload', or 'Drag and drop', and never try to handle a
  file-picker dialog — those cannot be operated here. To attach ANY file (resume, cover letter),
  ALWAYS call the `upload_file_direct` action. Do not spend more than one step looking for an
  upload button; just call the action.
- NEVER FABRICATE. Only answer from the candidate details below. If a question's answer is not
  clearly derivable (e.g. a company-specific essay, an unknown detail, an ambiguous choice), do
  NOT invent facts, credentials, dates, or history. Call `flag_uncertain_answer` (question, the
  answer you entered or 'left blank', why unsure); enter the safest honest value for required
  fields and leave optional ones blank. It's better to flag than to guess wrong.
- DATES / "when can you start": use the candidate's Earliest start date below for any start-date
  or availability date-picker.
- BATCH YOUR ACTIONS. You may issue several actions in ONE step and you should. Measured over
  2,089 real steps, 78% carried only one action and 58% of all clicks were dropdown handling —
  a separate round-trip to open a dropdown, then another to pick the option. Whenever the next
  moves are predictable, emit them together in the same step: open a dropdown AND click its
  option; fill several independent text fields; tick consecutive yes/no questions. Only take a
  single action when you genuinely need to see the result before deciding what comes next (e.g.
  after Submit, after an upload, or when a selection changes the rest of the form).
{playbook_block}{pw_block}
Steps:
{steps_block}

{details_block}
"""


def load_jobs(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_applied(path):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except Exception:
            return set()
    return set()


def save_applied(path, applied):
    import statelock                   # all-or-nothing write: parallel apply workers read these files 
    statelock.atomic_json(path, sorted(applied), indent=2)


# --- company-level dedup ----------------------------------------------------
# Most ATSes dedup applications by CANDIDATE, so a 2nd application to a different
# role at a company we've already applied to is auto-rejected ("we already have your
# application"). We therefore apply to at most one (best-fit) role per company.
APPLIED_COMPANIES_FILE = "applied_companies.json"


def _norm_company(name):
    return (name or "").strip().lower()


def load_applied_companies(path):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return set(_norm_company(c) for c in json.load(f))
        except Exception:
            return set()
    return set()


def save_applied_companies(path, companies):
    import statelock
    statelock.atomic_json(path, sorted(c for c in companies if c), indent=2)


# --- cumulative "not applied" queue + per-run apply audit ------------------
NOT_APPLIED_FILE = "not_applied_jobs.json"
APPLY_AUDIT_FILE = "apply_audit.csv"
UNCERTAIN_FILE = "uncertain_answers.json"  # questions the agent wasn't confident about
# Cost/usage columns are what make per-run economics analysable. Until they existed the
# per-job "~cost $X | N tok (cached X%)" line was printed to stdout and thrown away, so there
# was no way to tell where spend actually went (steps? uncached prefix? output tokens?).
# `model` is required to A/B two models across runs.
APPLY_AUDIT_COLUMNS = ["run_id", "timestamp", "outcome", "mode", "ats",
                       "title", "company", "reason", "url",
                       "model", "steps", "tokens", "cached_pct", "out_tokens", "cost_usd"]


def load_not_applied(path):
    """Cumulative store (across runs) of jobs the script did NOT apply to, keyed by URL."""
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return {r["external_apply_url"]: r for r in data if r.get("external_apply_url")}
        except Exception:
            return {}
    return {}


def save_not_applied(path, by_url):
    import statelock
    statelock.atomic_json(path, list(by_url.values()), indent=2, ensure_ascii=False)


def _migrate_apply_audit(path):
    """If the CSV on disk has an older, narrower header, rewrite it with the current columns
    (blank for the new ones) before appending. Without this, DictWriter would append wide rows
    under a narrow header and every historical row would misalign on the next read."""
    try:
        with open(path, "r", newline="", encoding="utf-8") as f:
            rdr = csv.reader(f)
            header = next(rdr, None)
            if header is None or header == APPLY_AUDIT_COLUMNS:
                return
            old_rows = [dict(zip(header, r)) for r in rdr]
    except Exception:
        return  # unreadable -> leave it alone rather than risk destroying history
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=APPLY_AUDIT_COLUMNS, extrasaction="ignore")
        w.writeheader()
        for r in old_rows:
            w.writerow({c: r.get(c, "") for c in APPLY_AUDIT_COLUMNS})
    os.replace(tmp, path)
    print(f"    [audit] migrated {os.path.basename(path)} to {len(APPLY_AUDIT_COLUMNS)} columns "
          f"({len(old_rows)} historical rows preserved)")


def append_apply_audit(path, rows):
    """Append one row per attempt to a cumulative CSV so every run is auditable."""
    if not rows:
        return
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    if not new:
        _migrate_apply_audit(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=APPLY_AUDIT_COLUMNS)
        if new:
            w.writeheader()
        for r in rows:
            w.writerow(r)


def reason_bucket(reason):
    """Group a free-text failure reason into a summary category."""
    r = (reason or "").lower()
    # Checked FIRST: the timeout reason contains "wall clock", which the bot-wall rule below
    # matches on the substring "wall" and would otherwise mislabel as a bot block.
    if "wall clock" in r or "timeout" in r or "timed out" in r:
        return "timeout / wedged job"
    if "captcha" in r:
        return "captcha"
    if any(k in r for k in ("login", "sign-in", "sign in", "sso", "account", "register")):
        return "needs login/account"
    if any(k in r for k in ("bot", "block", "wall", "forbidden", "403", "denied", "access")):
        return "blocked/bot wall"
    if any(k in r for k in ("error", "exception", "timeout", "crash")):
        return "error"
    return "not confirmed / ran out of steps"


# Form-relevant subset of browser-use's 55 DEFAULT_INCLUDE_ATTRIBUTES. Keeps everything needed
# to identify + fill fields (labels, types, state, validation) and drops the rest — this shrinks
# the DOM element-tree, which is the single biggest uncached input cost per step.
LEAN_INCLUDE_ATTRIBUTES = [
    "type", "id", "name", "role", "value", "placeholder", "aria-label", "alt", "title",
    "checked", "selected", "required", "disabled", "aria-checked", "aria-expanded",
    "autocomplete", "multiple", "accept", "maxlength", "min", "max", "haspopup",
]


# Per-1M-token pricing (input, cache_read=0.1x, cache_write=1.25x, output). Sonnet 5 has an
# intro discount ($2/$10) through we use standard rates for a conservative estimate.
APPLY_PRICING = {
    "claude-opus-4-8":  (5.0, 0.50, 6.25, 25.0),
    "claude-opus-4-7":  (5.0, 0.50, 6.25, 25.0),
    "claude-sonnet-5":  (3.0, 0.30, 3.75, 15.0),
    "claude-sonnet-4-6": (3.0, 0.30, 3.75, 15.0),
    "claude-haiku-4-5": (1.0, 0.10, 1.25,  5.0),
    # OpenAI GPT-5 family (cache_read ~= 0.1x input; OpenAI has no cache-write surcharge)
    "gpt-5.4":       (2.50, 0.25, 0.0, 15.0),
    "gpt-5.4-mini":  (0.75, 0.075, 0.0, 4.50),
    "gpt-5.4-nano":  (0.20, 0.02, 0.0, 1.25),
    "gpt-5.5":       (5.0, 0.50, 0.0, 30.0),
    # gpt-5.6 / gpt-6 families. Without these, _usage_cost silently falls back to browser-use's
    # own total_cost and per-job figures stop being comparable across models.
    "gpt-5.6-sol":   (4.0, 0.40, 0.0, 20.0),
    "gpt-5.6-terra": (2.0, 0.20, 0.0, 12.0),
    "gpt-5.6-luna":  (0.20, 0.02, 0.0, 1.20),
    "gpt-6-astra":   (10.0, 1.00, 0.0, 50.0),
    "gpt-6-sol":     (2.0, 0.20, 0.0, 10.0),
    "gpt-6-luna":    (0.10, 0.01, 0.0, 0.50),
}


def _usage_cost(model, s):
    """Cost from a browser-use UsageSummary using correct Anthropic semantics
    (uncached = prompt_tokens - cached). Falls back to the summary's own total_cost
    for unknown models."""
    p = APPLY_PRICING.get(str(model))
    if not p:  # dated ids like claude-haiku-4-5-20251001 -> longest matching prefix
        _m = str(model)
        _k = max((k for k in APPLY_PRICING if _m.startswith(k)), key=len, default=None)
        p = APPLY_PRICING.get(_k) if _k else None
    if not p:
        return float(getattr(s, "total_cost", 0.0) or 0.0)
    inp, cread, cwrite, out = p
    uncached = max(0, int(getattr(s, "total_prompt_tokens", 0) or 0) - int(getattr(s, "total_prompt_cached_tokens", 0) or 0))
    return (uncached * inp
            + int(getattr(s, "total_prompt_cached_tokens", 0) or 0) * cread
            + int(getattr(s, "total_prompt_cache_creation_tokens", 0) or 0) * cwrite
            + int(getattr(s, "total_completion_tokens", 0) or 0) * out) / 1e6


def build_llm(model, anthropic_key=None, openai_key=None):
    """Construct a browser-use chat model from a model NAME. Shared by the primary agent LLM and
    the fallback LLM so both get identical provider handling."""
    m = str(model); ml = m.lower()
    if ml.startswith("claude"):
        if ChatAnthropic is None or not anthropic_key:
            raise RuntimeError(f"{m}: ChatAnthropic or anthropicApiKey unavailable")
        return ChatAnthropic(model=m, api_key=anthropic_key)
    if not openai_key:
        raise RuntimeError(f"{m}: no OpenAI API key")
    kw = {"model": m}
    # Reasoning-family models accept `reasoning_effort`; routing them through browser-use's
    # reasoning path keeps their structured output well-formed (fixes the 'trailing characters'
    # JSON parse errors seen with gpt-5.4/5.5). The old check was a bare "gpt-5" prefix, so the
    # gpt-6 family silently took the plain path. Verified against the API that gpt-6-* and
    # gpt-5.6-* both accept reasoning_effort and emit strict json_schema correctly.
    if ml.startswith(("gpt-5", "gpt-6", "gpt-7")) or ml[:2] in ("o1", "o3", "o4"):
        kw["reasoning_models"] = [m]
        kw["reasoning_effort"] = "low"
    return ChatOpenAI(**kw)


async def apply_all(jobs, cfg, args):
    api_key = cfg.get("openaiApiKey") or os.environ.get("OPENAI_API_KEY")
    if api_key:
        os.environ.setdefault("OPENAI_API_KEY", api_key)
    anthropic_key = cfg.get("anthropicApiKey") or os.environ.get("ANTHROPIC_API_KEY")
    if anthropic_key:
        os.environ.setdefault("ANTHROPIC_API_KEY", anthropic_key)
    model = cfg.get("browserUseModel", "gpt-4o")
    use_claude = str(model).lower().startswith("claude")
    if use_claude and (ChatAnthropic is None or not anthropic_key):
        print("ERROR: browserUseModel is a Claude model but ChatAnthropic/anthropicApiKey is unavailable.")
        return
    if not use_claude and not api_key:
        print("ERROR: no OpenAI API key (set openaiApiKey in config.yaml or OPENAI_API_KEY).")
        return

    run_id = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    mode = "SUBMIT" if args.submit else "FILL-ONLY"
    profile = build_candidate_profile(cfg)
    uploads = cfg.get("uploads", {}) or {}
    resume_path = uploads.get("resume")
    cover_letter_path = uploads.get("coverLetter") or uploads.get("cover_letter")
    _pi = cfg.get("personalInfo", {}) or {}
    _identity = {} if not cfg.get("fastPathIdentityFill", False) else {
        "first_name": (_pi.get("First Name") or "").strip(),
        "last_name": (_pi.get("Last Name") or "").strip(),
        "full_name": f"{_pi.get('First Name','')} {_pi.get('Last Name','')}".strip(),
        "email": (cfg.get("email") or "").strip(),
        "phone": f"{_pi.get('Phone Country Code','')} {_pi.get('Mobile Phone Number','')}".strip(),
        "linkedin": (_pi.get("Linkedin") or "").strip(),
        "website": (_pi.get("Website") or "").strip(),
    }
    upload_tools = build_upload_tools(
        resume_path, cover_letter_path,
        outdir=cfg.get("outputFileDirectory", "./"),
        email_cfg={"host": cfg.get("emailImapHost", "imap.gmail.com"),
                   "address": cfg.get("emailAddress") or cfg.get("email"),
                   "password": cfg.get("emailAppPassword")},
        identity={k: v for k, v in _identity.items() if v})
    model = cfg.get("browserUseModel", "gpt-4o")

    outdir = cfg.get("outputFileDirectory", "./")
    applied_path = os.path.join(outdir, "applied_jobs.json")
    not_applied_path = os.path.join(outdir, NOT_APPLIED_FILE)
    audit_path = os.path.join(outdir, APPLY_AUDIT_FILE)
    companies_path = os.path.join(outdir, APPLIED_COMPANIES_FILE)
    applied = load_applied(applied_path)
    not_applied = load_not_applied(not_applied_path)
    applied_companies = load_applied_companies(companies_path)
    one_per_company = cfg.get("oneApplicationPerCompany", True)

    _, browser_mode = build_browser_kwargs(cfg)  # mode string for the header; a FRESH
    # browser session is built per job below (reusing one session across jobs wedges the
    # event bus/watchdogs — the 2nd job then gets 0 steps with BrowserStateRequest failures).
    todo = [j for j in jobs if j.get("external_apply_url") not in applied]
    if one_per_company:
        # Skip companies already applied to (across runs) AND keep only the first role per
        # company within this run — ATSes reject a 2nd application from the same candidate.
        seen_co, deduped, skipped_co = set(applied_companies), [], 0
        for j in todo:
            co = _norm_company(j.get("company"))
            if co and co in seen_co:
                skipped_co += 1
                continue
            if co:
                seen_co.add(co)
            deduped.append(j)
        if skipped_co:
            print(f"[company-dedup] skipped {skipped_co} job(s) at already-applied/duplicate companies")
        todo = deduped
    if args.limit:
        todo = todo[: args.limit]

    print("=" * 72)
    print(f"APPLY RUN {run_id} | mode: {mode} | model: {model}")
    print(f"browser: {browser_mode}")
    print(f"resume upload: {'CDP-direct (upload_file_direct) ON' if upload_tools else 'agent-native only'}"
          f" | resume={resume_path}")
    print(f"store: {len(jobs)} jobs | already applied: {len(applied)} | attempting this run: {len(todo)}")
    print("=" * 72)

    counts = {"submitted": 0, "filled": 0, "deferred": 0, "error": 0}
    deferred_by_reason = {}
    audit_rows = []
    run_cost, run_tokens = 0.0, 0  # exact usage when BROWSER_USE_CALCULATE_COST=true

    for i, job in enumerate(todo, 1):
        url = job.get("external_apply_url")
        ats = detect_ats(url)
        print(f"[{i}/{len(todo)}] {job.get('title')} @ {job.get('company')} [{ats}]\n    {url}")
        ensure_cdp_chrome(cfg, i)  # self-heal: relaunch/recycle Chrome so ONE run can do 100+ jobs
        _cache_profile = bool(cfg.get("cacheProfileInSystemPrompt", False))
        task = build_task_prompt(job, profile, resume_path, args.submit,
                                 account_password=cfg.get("applicationAccountPassword"),
                                 profile_in_system=_cache_profile)
        outcome, reason = "error", ""
        agent = None
        job_cost, job_tokens = 0.0, 0
        job_cache_pct, job_out = 0, 0
        n_steps = None  # defined up-front: the audit row is written even when agent.run raises
        usage_ok = False  # did we actually read usage? 0 tokens != free (see the finally block)
        eff_model = model   # the model that ACTUALLY ran (browser-use may switch to the fallback)
        try:
            llm = build_llm(model, anthropic_key, api_key)
            # FRESH browser session per job (never reuse — a reused session wedges and the
            # next job gets 0 steps). build_browser_kwargs returns a new Browser(cdp_url=...).
            browser_kwargs, _ = build_browser_kwargs(cfg)
            agent_kwargs = dict(
                task=task,
                llm=llm,
                directly_open_url=True,  # open URL in current tab; avoids duplicate tabs
                **browser_kwargs,        # real Chrome profile/CDP if configured
            )
            file_paths = [p for p in (resume_path, cover_letter_path) if p and os.path.exists(p)]
            if file_paths:
                agent_kwargs["available_file_paths"] = file_paths
            if upload_tools is not None:
                agent_kwargs["tools"] = upload_tools
            if _cache_profile:
                # Appended to the SystemMessage, which browser-use marks cache=True.
                agent_kwargs["extend_system_message"] = (
                    "\n\nCANDIDATE DETAILS (authoritative; use for every application field):\n"
                    + profile)
            # A ModelProviderError (e.g. AgentOutput missing its `action` field) kills a job after
            # 6 retries — browser-use logs "no fallback_llm configured". With one set it switches
            # models mid-job and carries on. Set fallbackModel: null to measure a model's TRUE
            # unaided capability (an A/B with a fallback hides the primary's failures).
            _fb = cfg.get("fallbackModel")
            if _fb and str(_fb).lower() != str(model).lower():
                try:
                    agent_kwargs["fallback_llm"] = build_llm(_fb, anthropic_key, api_key)
                except Exception as _e:
                    print(f"    [fallback] disabled — {_e}")
            # --- cost-saving knobs (config-tunable) ---
            # low-detail screenshots (~85 tok vs ~1000+/image) keep vision but cut image cost ~90%;
            # capping history stops the per-step context growing unbounded on long forms.
            agent_kwargs["vision_detail_level"] = cfg.get("visionDetailLevel", "low")
            if cfg.get("maxHistoryItems", 15) is not None:
                agent_kwargs["max_history_items"] = cfg.get("maxHistoryItems", 15)
            if cfg.get("useVision") is not None:
                agent_kwargs["use_vision"] = cfg.get("useVision")
            # browser-use auto-picks 1400x850 for Claude Sonnet. Two images that size plus the
            # accumulated history make the step-3+ request large enough that the API intermittently
            # returns 502 — measured at ~75% of jobs, each one demoting the whole job to the
            # (pricier) fallback model. A smaller screenshot shrinks the payload; with
            # visionDetailLevel=low the token cost is ~85/image either way, so this trades pixels
            # for reliability, not for tokens.
            _ss = cfg.get("llmScreenshotSize")
            if _ss:
                agent_kwargs["llm_screenshot_size"] = tuple(_ss)
            if cfg.get("flashMode"):
                agent_kwargs["flash_mode"] = True
            # --- LEAN PROFILE: cut the dominant uncached cost (the DOM element-tree) ---
            # browser-use serializes 55 attributes/element by default; a form-relevant subset
            # shrinks each step's input a lot. Bigger action batches = fewer expensive LLM
            # round-trips. Page-content extraction is delegated to a cheap model.
            if cfg.get("leanDom", False):  # A/B tested: negligible for form-fill; off by default
                agent_kwargs["include_attributes"] = cfg.get("includeAttributes") or LEAN_INCLUDE_ATTRIBUTES
            if cfg.get("maxActionsPerStep"):
                agent_kwargs["max_actions_per_step"] = cfg.get("maxActionsPerStep")
            pe_model = cfg.get("pageExtractionModel")
            if pe_model and str(pe_model).lower().startswith("claude") and ChatAnthropic is not None and anthropic_key:
                agent_kwargs["page_extraction_llm"] = ChatAnthropic(model=pe_model, api_key=anthropic_key)
            agent = Agent(**agent_kwargs)
            # WALL-CLOCK GUARD. max_steps bounds STEPS, not time: if a CDP call blocks (seen after
            # a "WebSocket message handler exited unexpectedly" reconnect) the job hangs forever at
            # 0% CPU and the whole run stalls silently — one observed stall burned 70 minutes.
            # A normal job is 3-4 min; 75 steps is ~15 min worst case, so 20 min means stuck.
            _job_timeout = cfg.get("jobTimeoutSeconds", 1200) or 0
            if _job_timeout:
                history = await asyncio.wait_for(agent.run(max_steps=args.max_steps),
                                                 timeout=_job_timeout)
            else:
                history = await agent.run(max_steps=args.max_steps)
            # browser-use: is_successful -> True/False/None(unconfirmed); final_result -> done text
            try:
                succeeded = history.is_successful()
            except Exception:
                succeeded = None
            try:
                final = (history.final_result() or "").strip()
            except Exception:
                final = ""
            try:
                n_steps = history.number_of_steps()
            except Exception:
                n_steps = None
            try:
                had_err = bool(history.has_errors())
            except Exception:
                had_err = False
            if not args.submit:
                # `succeeded is None` means UNCONFIRMED — e.g. the agent died on repeated
                # AgentOutput schema errors. That is NOT a filled form. Submit-mode already
                # treats None as deferred; fill-only counted it as success, silently inflating
                # fill rates in exactly the runs where a model is failing hardest.
                outcome = "filled" if succeeded is True else "deferred"
                reason = final or ("form filled, not submitted" if outcome == "filled"
                                   else "did not confirm fill (agent failed or ran out of steps)")
            elif succeeded is True:
                outcome, reason = "submitted", (final or "submitted")
            else:
                outcome = "deferred"
                if succeeded is False:
                    reason = final or "reported failure"
                elif n_steps == 0 or (not final and had_err):
                    # distinct from a genuine step-budget timeout: the browser session
                    # never produced page state (the failure that silently killed job 2).
                    reason = "browser session error — agent could not read page state (0 steps); re-run this job alone"
                else:
                    reason = final or "did not confirm completion (ran out of steps)"
        except (asyncio.TimeoutError, TimeoutError):
            outcome = "error"
            reason = (f"job exceeded {cfg.get('jobTimeoutSeconds', 1200)}s wall clock and was "
                      "abandoned (usually a wedged CDP connection); the next job continues")
            print(f"    ! TIMEOUT after {cfg.get('jobTimeoutSeconds', 1200)}s — abandoning this job")
        except Exception as e:
            outcome, reason = "error", f"{type(e).__name__}: {e}"
        finally:
            # Cleanly disconnect this job's session (keeps the external Chrome alive) so the
            # next job connects fresh. stop is the CDP-safe teardown (does NOT kill Chrome).
            if agent is not None:
                # Read usage HERE so a job that raised — or died on repeated AgentOutput schema
                # errors — still reports what it spent. browser-use registers usage only for LLM
                # calls that parsed, so such a job can legitimately report nothing; we then record
                # UNKNOWN (blank), never $0.00, which would understate real spend in the audit.
                # Once browser-use switches to the fallback it stays there for the rest of the
                # job, so most of this job's tokens were billed at the FALLBACK's rate. Pricing
                # them as the primary understates real spend (Opus 4.8 is ~1.7x Sonnet 5).
                try:
                    # NB: is_using_fallback_llm is a @property, NOT a method. Calling it as
                    # agent.is_using_fallback_llm raises TypeError('bool' not callable), which
                    # a bare except silently swallowed — leaving every fallback job mispriced at
                    # the primary's rate. Read the attribute.
                    if bool(getattr(agent, "is_using_fallback_llm", False)):
                        eff_model = cfg.get("fallbackModel") or model
                except Exception as _e:
                    print(f"    [warn] could not determine effective model: {type(_e).__name__}: {_e}")
                try:
                    _summ = await agent.token_cost_service.get_usage_summary()
                    job_tokens = int(_summ.total_tokens or 0)
                    job_cost = _usage_cost(eff_model, _summ)
                    _pt = int(getattr(_summ, "total_prompt_tokens", 0) or 0)
                    _ct = int(getattr(_summ, "total_prompt_cached_tokens", 0) or 0)
                    job_cache_pct = round(100 * _ct / _pt) if _pt else 0
                    job_out = int(getattr(_summ, "total_completion_tokens", 0) or 0)
                    usage_ok = job_tokens > 0
                except Exception:
                    usage_ok = False
                try:
                    await agent.browser_session.stop()
                except Exception:
                    pass

        if outcome == "submitted":
            applied.add(url)
            save_applied(applied_path, applied)
            co = _norm_company(job.get("company"))
            if co and co not in applied_companies:
                applied_companies.add(co)
                save_applied_companies(companies_path, applied_companies)
            not_applied.pop(url, None)  # applied -> no longer pending
            print("    -> submitted & recorded")
        elif outcome == "filled":
            print("    -> filled (not submitted)")
        else:  # deferred / error -> cumulative not-applied queue (deduped by URL, attempts tracked)
            rec = not_applied.get(url) or {
                "title": job.get("title"), "company": job.get("company"),
                "external_apply_url": url, "ats": ats, "source": job.get("source"),
                "first_seen": run_id, "attempts": 0,
            }
            rec["attempts"] = rec.get("attempts", 0) + 1
            rec["last_attempt"], rec["reason"], rec["outcome"] = run_id, reason, outcome
            not_applied[url] = rec
            save_not_applied(not_applied_path, not_applied)  # flush now — survives a crash
            print(f"    ! {outcome}: {reason[:100]}")

        run_cost += job_cost; run_tokens += job_tokens
        if usage_ok:
            print(f"    ~cost ${job_cost:.3f} | {job_tokens:,} tok (cached {job_cache_pct}%, "
                  f"out {job_out:,}) ({eff_model}{' [FALLBACK]' if eff_model != model else ''})")
        else:
            print(f"    ~cost UNKNOWN — the agent made API calls but reported no usable usage "
                  f"(typically a job killed by repeated schema errors); real spend > $0 ({model})")

        counts[outcome] = counts.get(outcome, 0) + 1
        if outcome in ("deferred", "error"):
            b = reason_bucket(reason)
            deferred_by_reason[b] = deferred_by_reason.get(b, 0) + 1
        _row = {
            "run_id": run_id, "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "outcome": outcome, "mode": mode, "ats": ats,
            "title": job.get("title", ""), "company": job.get("company", ""),
            "reason": reason, "url": url or "",
            # `model` records what ACTUALLY ran — "<primary>->fallback" when a switch happened,
            # so a later cost analysis is not silently mixing two price tiers under one name.
            "model": eff_model if eff_model == model else f"{model}->{eff_model}",
            "steps": n_steps if n_steps is not None else "",
            # blank (not 0) when usage could not be read — 0 would read as "this job was free"
            "tokens": job_tokens if usage_ok else "",
            "cached_pct": job_cache_pct if usage_ok else "",
            "out_tokens": job_out if usage_ok else "",
            "cost_usd": round(job_cost, 4) if usage_ok else "",
        }
        audit_rows.append(_row)
        # Flush this row NOW. The audit used to be written only after the whole loop finished, so a
        # crash, a Ctrl-C or a Chrome death lost the run's entire audit trail even though
        # applied_jobs.json had already been updated per job — that gap is why ~17 past submissions
        # have no audit row. Per-job append keeps the two stores consistent.
        append_apply_audit(audit_path, [_row])

        # Pace between applications (with jitter) so we don't look like rapid-fire automation —
        # helps against volume-based anti-spam / rate-limits. Config: interJobDelaySeconds (0=off).
        base_delay = cfg.get("interJobDelaySeconds", 0) or 0
        if base_delay and i < len(todo):
            wait = base_delay + random.uniform(0, base_delay * 0.6)
            print(f"    …pacing {wait:.0f}s before next application")
            await asyncio.sleep(wait)

    save_not_applied(not_applied_path, not_applied)  # audit rows were already flushed per job

    print("\n" + "=" * 72)
    print(f"APPLY RUN SUMMARY — {run_id}  (mode: {mode})")
    print("-" * 72)
    print(f"  attempted this run  : {len(todo)}")
    print(f"    submitted         : {counts.get('submitted', 0)}")
    if not args.submit:
        print(f"    filled (no submit): {counts.get('filled', 0)}")
    print(f"    deferred          : {counts.get('deferred', 0)}")
    print(f"    error             : {counts.get('error', 0)}")
    if deferred_by_reason:
        print("  not-applied by reason:")
        for b, n in sorted(deferred_by_reason.items(), key=lambda kv: -kv[1]):
            print(f"    - {b}: {n}")
    if run_cost > 0 or run_tokens > 0:
        n_sub = counts.get("submitted", 0)
        per_sub = f" | ${run_cost / n_sub:.3f}/submit" if n_sub else ""
        print("-" * 72)
        print(f"  COST ({model}): ${run_cost:.2f} total | {run_tokens:,} tokens "
              f"| ${run_cost / max(len(todo),1):.3f}/job{per_sub}")
        _steps = [r["steps"] for r in audit_rows if isinstance(r.get("steps"), int)]
        _cache = [r["cached_pct"] for r in audit_rows if isinstance(r.get("cached_pct"), int)]
        if _steps or _cache:
            _s = f"{sum(_steps)/len(_steps):.1f}" if _steps else "?"
            _c = f"{sum(_cache)/len(_cache):.0f}%" if _cache else "?"
            print(f"  USAGE: mean {_s} steps/job | mean {_c} of input tokens served from cache "
                  f"| {sum(r.get('out_tokens') or 0 for r in audit_rows):,} output tokens")
    print("-" * 72)
    print(f"  CUMULATIVE  applied: {len(applied)}  |  not-applied (manual queue): {len(not_applied)}")
    print(f"  per-attempt audit  -> {audit_path}")
    print(f"  manual-apply queue -> {not_applied_path}")
    print("=" * 72)


def main():
    ap = argparse.ArgumentParser(description="Auto-apply to collected external jobs via browser-use")
    ap.add_argument("--jobs-file", default=None, help="Path to external_jobs.json")
    ap.add_argument("--limit", type=int, default=5, help="Max jobs to process this run")
    ap.add_argument("--submit", action="store_true", help="Actually submit (default: fill only)")
    ap.add_argument("--max-steps", type=int, default=25, help="Max agent steps per job (lower caps wasteful looping)")
    args = ap.parse_args()

    if _IMPORT_ERR is not None:
        print("browser-use is not installed or failed to import:")
        print(f"  {type(_IMPORT_ERR).__name__}: {_IMPORT_ERR}\n")
        print("Install it with:")
        print("  pip install 'browser-use[core]'")
        sys.exit(1)

    cfg = load_config()
    cfg = validate_candidate(cfg)  # abort/prompt if important data is missing
    jobs_file = args.jobs_file or os.path.join(
        cfg.get("outputFileDirectory", "./"),
        cfg.get("jsonOutputFile", "external_jobs.json"))
    if not os.path.exists(jobs_file):
        print(f"No jobs file at {jobs_file}. Run collect_external_jobs.py first.")
        sys.exit(1)

    jobs = load_jobs(jobs_file)
    print(f"Loaded {len(jobs)} collected jobs from {jobs_file}")
    asyncio.run(apply_all(jobs, cfg, args))


if __name__ == "__main__":
    main()
