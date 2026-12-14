# Setup — personalize & run

A logged-out job collector + AI fit-filter + browser-apply pipeline. Nothing here
contains the original author's data — you plug in your own via `config.yaml`.

## 1. Install

```bash
python -m venv .venv && source .venv/bin/activate      # (Windows: .venv\Scripts\activate)
pip install -r requirements.txt
# Optional, only for auto-applying (heavy: downloads Chromium):
pip install browser-use && python -m playwright install chromium
```

## 2. Make your config

```bash
cp config.example.yaml config.yaml      # config.yaml is gitignored — your secrets stay local
```

Then edit `config.yaml` and fill in **your** values:
- `openaiApiKey` — your OpenAI key (used for the AI fit-filter)
- `email` / `password` — your LinkedIn login (only the Easy-Apply bot uses these; the collector does **not** log in)
- `textResume` + `uploads.resume` — paths to your résumé (.txt and .pdf)
- `personalInfo`, `experience`, `eeo` — your details (used to fill application forms)
- `positions`, `locations` (keep `Remote` if you want remote-only)

## 3. Personalize the AI fit-filter (the important part)

This is what decides which jobs are "a fit for you." It's **all in config — no code edits**:
- Your background comes from your résumé (`textResume`).
- Your rubric is `jobPreferences.criteria` in `config.yaml` — rewrite it for your own
  target roles, max years of experience, must-be-remote, deal-breakers, etc.

To sanity-check your rubric on a few sample jobs before a big run, set `debug: True`
(prints the model's reasoning) and watch the verdicts.

## 4. Collect jobs (no login, won't affect your LinkedIn recommendations)

```bash
python collect_external_jobs.py
```
Pulls from `sources` (indeed + remotive + remoteok + greenhouse/lever/ashby), filters by
your rubric, and **accumulates** into `external_jobs.json`. Re-run anytime; it dedups.
Review the filter's accuracy with `python review_audit.py`.

## 4b. Location (remote vs a city like Hyderabad/Bangalore)

By default this collects **remote** jobs. To target a city instead, in `config.yaml`:
- `remote: false`
- `locations: [Hyderabad, Bangalore]`   (Indeed city search)
- `countryIndeed: India`
- `locationKeywords: [hyderabad, bangalore, bengaluru, remote]`   (filters the ATS feeds)
- drop `remotive`/`remoteok` from `sources` (those are remote-only boards)
- in `jobPreferences.criteria`, change the "must be remote" rule to "must be in
  Hyderabad/Bangalore (or remote-India)"

## 5. Scale the company list (more companies = more jobs)

The ATS feeds read company tokens from `ats_companies.json`. Grow it automatically:
```bash
python discover_ats_tokens.py ats_candidates.txt   # verifies which slugs have a real board, merges them
```
Add company names/slugs to `ats_candidates.txt` (one per line) and re-run.

## 6. Apply (optional, off-LinkedIn)

```bash
python apply_with_browser_use.py --limit 5            # FILL-ONLY (review before submit)
python apply_with_browser_use.py --limit 5 --submit   # actually submit
```
Tip: for sites that block automation, point it at your real Chrome — set `browserCdpUrl`
in config (see comments in `config.example.yaml`) and launch Chrome with
`--remote-debugging-port=9222`.

## 7. Auto: collect + apply in ONE command

```bash
./run_pipeline.sh             # collect, then FILL-ONLY apply to 10 (review; nothing submitted)
./run_pipeline.sh 25          # collect, then FILL-ONLY apply to 25
./run_pipeline.sh 25 submit   # collect, then SUBMIT real applications to 25
```
Start with FILL-ONLY to confirm the forms look right, then add `submit`.
To run it on a schedule (e.g. daily), add a cron entry, e.g.:
`0 9 * * *  cd /path/to/project && ./run_pipeline.sh 25 submit >> pipeline.log 2>&1`

## Notes
- Self-contained: no LinkedIn login or Selenium. The AI fit-filter lives in `ai_fit.py`;
  everything else derives from your `config.yaml`.
- More detail on the collector: see `EXTERNAL_JOBS_PIPELINE.md`.
- Auto-applying may conflict with some sites' Terms of Service — use responsibly,
  keep a human in the loop, and don't mass-spam.
