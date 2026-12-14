#!/usr/bin/env python3
"""Resilient autonomous apply loop: run small mini-batches, each with a FRESH stealth Chrome,
so Chrome death/accumulation can't wipe a long run. Reselects candidates each batch (Lever-first,
excludes already-applied), stops when the no-gate pool is exhausted. LIMIT-safe + restartable."""
import os, sys, re, json, time, asyncio, types, subprocess
import requests
GO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # the repo folder
sys.path.insert(0, GO); os.chdir(GO)
import apply_with_browser_use as a

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
PROFILE = os.environ.get("CHROME_PROFILE_DIR") or os.path.join(GO, ".chrome-cdp-profile")   # a throwaway Chrome profile
MINI = int(os.environ.get("MINI", "8"))
MAX_BATCHES = int(os.environ.get("MAX_BATCHES", "10"))

NOGATE = {"ashby", "lever", "smartrecruiters", "recruitee"}
CORE = re.compile(r"machine learning|ml engineer|ai engineer|applied|data scien|deep learning|nlp|llm|software engineer|backend|full ?stack|generative|agentic|platform|developer|infrastructure", re.I)
ML = re.compile(r"machine learning|ml engineer|ai engineer|applied|data scien|deep learning|nlp|llm|generative|agentic", re.I)
remote = lambda j: "remote" in (j.get("location") or "").lower()
DEAD = set()                       # posting URLs known to be closed
SKIP_CO = set()                    # company slugs to leave out of this loop
ATS_RANK = {"lever": 0, "smartrecruiters": 0, "recruitee": 0, "ashby": 1}


def relaunch_chrome():
    subprocess.run(["pkill", "-f", "chrome-cdp-profile"], capture_output=True)
    time.sleep(3)
    subprocess.Popen([CHROME, "--remote-debugging-port=9222", f"--user-data-dir={PROFILE}",
                      "--remote-allow-origins=*", "--disable-blink-features=AutomationControlled",
                      "--disable-infobars", "--no-first-run", "--no-default-browser-check",
                      "--disable-features=Translate", "about:blank"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(25):
        time.sleep(1)
        try:
            requests.get("http://localhost:9222/json/version", timeout=2)
            return True
        except Exception:
            pass
    return False


def build_cand(cfg):
    store = json.load(open("external_jobs.json"))
    cand = [j for j in store
            if j.get("external_apply_url") not in DEAD and (j.get("company") or "").lower() not in SKIP_CO
            and a.detect_ats(j.get("external_apply_url", "")) in NOGATE
            and remote(j) and CORE.search(j.get("title", "") or "")]
    cand.sort(key=lambda j: (ATS_RANK.get(a.detect_ats(j["external_apply_url"]), 2),
                             0 if ML.search(j.get("title", "") or "") else 1, j.get("company", "")))
    return cand


os.environ["BROWSER_USE_CALCULATE_COST"] = "true"
for b in range(1, MAX_BATCHES + 1):
    print(f"\n########## MINI-BATCH {b}/{MAX_BATCHES} — relaunching fresh stealth Chrome ##########", flush=True)
    if not relaunch_chrome():
        print("!! Chrome relaunch failed — aborting", flush=True); break
    cfg = a.load_config()
    cfg["browserCdpUrl"] = "http://localhost:9222"; cfg["browserUseModel"] = "claude-sonnet-5"
    cfg = a.validate_candidate(cfg)
    cand = build_cand(cfg)  # apply_all's company-dedup drops already-applied
    remaining = len({(j.get('company') or '').lower() for j in cand
                     if (j.get('company') or '').lower() not in set(json.load(open('applied_companies.json')))})
    print(f"[orchestrate] ~{remaining} fresh no-gate companies remain", flush=True)
    if remaining == 0:
        print("[orchestrate] pool exhausted — done.", flush=True); break
    args = types.SimpleNamespace(submit=True, limit=MINI, max_steps=75, jobs_file=None)
    try:
        asyncio.run(a.apply_all(cand, cfg, args))
    except Exception as e:
        print(f"[orchestrate] mini-batch {b} crashed: {type(e).__name__}: {e} — continuing", flush=True)

print("\n[orchestrate] FINISHED. Cumulative applied:", len(json.load(open('applied_jobs.json'))), flush=True)
