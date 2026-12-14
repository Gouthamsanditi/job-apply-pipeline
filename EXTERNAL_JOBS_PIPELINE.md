# External Jobs Pipeline (recommendation-safe)

Collect **external-apply jobs** (company ATS links — Workday, Greenhouse, Lever,
Ashby, JazzHR, career sites) and auto-apply with a browser agent, **without
affecting your LinkedIn recommendations.**

## Why this design

Your LinkedIn recommendations get polluted only by **logged-in activity** on your
account (clicking jobs, clicking "Apply on company website", visiting company
pages). The actual application happens on external ATS sites, which are entirely
off LinkedIn — so the apply step can never affect recommendations. Only
*collection* can, and we make collection **logged-out**.

Key constraint we discovered: **LinkedIn hides the real off-site apply URL from
logged-out users** (it's gated behind a sign-in wall). So a logged-out LinkedIn
scrape can't give you the company apply URL. **Indeed exposes it logged-out**, so
Indeed is the default source. The source board doesn't matter — the ATS
destination does.

```
Phase 1  collect_external_jobs.py   logged-out (JobSpy/Indeed)  -> external_jobs.json
Phase 2  apply_with_browser_use.py  browser-use on ATS sites    -> applications
         (neither phase logs into your LinkedIn account)
```

## Setup

```bash
pip install python-jobspy          # Phase 1
pip install browser-use            # Phase 2
playwright install chromium        # Phase 2
```

Config is reused from `config.yaml`. Relevant keys (see
`config_external_links_example.yaml`): `positions`, `locations`, `distance`,
`remote`, `jobTypes`, `date`, `companyBlacklist`, `titleBlacklist`,
`enableCompanySizeFilter`/`companySizeFilter`, plus the new
`sources`, `resultsWantedPerSearch`, `countryIndeed`, `jsonOutputFile`,
`browserUseModel`. AI job-fit filtering reuses `evaluateJobFit`, `openaiApiKey`,
`textResume`.

## Phase 1 — collect (logged-out)

```bash
python collect_external_jobs.py
```

- Searches each `position × location × source` via JobSpy with no login.
- Keeps only jobs with a usable external apply URL (`job_url_direct`).
- Applies blacklists, optional company-size filter (uses the scraped employee
  count — **no page visits**), and optional AI job-fit filter (same prompt as the
  Easy Apply bot).
- Writes `external_jobs.json`: an array of
  `{title, company, location, external_apply_url, description, source, ...}`.
- Prints a summary (raw / no_external_url / duplicate / blacklisted /
  size_filtered / ai_skipped / kept).

Notes: Indeed's `job_url_direct` is sometimes the raw ATS URL and sometimes an
`indeed.com/job/...` redirect that lands on the company form — both work for the
apply agent. For high volume, Indeed may rate-limit a single IP; use
`resultsWantedPerSearch` sensibly or add proxies (JobSpy supports `proxies`).

## Phase 2 — apply (browser-use, off LinkedIn)

```bash
python apply_with_browser_use.py --limit 5            # FILL-ONLY (review first)
python apply_with_browser_use.py --limit 5 --submit   # actually submit
```

- Reads `external_jobs.json`, builds a candidate profile from your config
  (`personalInfo`, `experience`, `eeo`, resume text) and drives a browser-use
  agent per job to fill the ATS form. Resume file (`uploads.resume`) is offered
  for upload.
- **Default is fill-only** (stops before final submit) so you can verify; add
  `--submit` to submit. Submitted jobs are recorded in `applied_jobs.json` and
  skipped on re-runs.
- Caveat: auto-applying to arbitrary ATS forms is best-effort — some require
  account creation/SSO/multi-step flows the agent may not complete.

## Tests

```bash
python test_external_jobs.py          # offline (deterministic, no network)
python test_external_jobs.py --live   # + tiny live Indeed smoke
```

## Legacy

`collect_external_links.py` / `main_external_links.py` is the original Selenium,
**logged-in** LinkedIn collector. It works but pollutes recommendations and
can't extract LinkedIn's off-site URLs without a logged-in click. Prefer the
logged-out pipeline above; keep the legacy one only if you specifically need
LinkedIn's listing set (run it on a burner account).
```
