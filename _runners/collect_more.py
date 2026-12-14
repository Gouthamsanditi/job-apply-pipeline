#!/usr/bin/env python3
"""Collect over ALL clean-ATS boards (reject-cache + dedup keep it cheap: only NEW roles judged)."""
import os, sys
GO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # the pipeline folder, wherever it lives
sys.path.insert(0, GO); os.chdir(GO)
import collect_external_jobs as cej

params = cej.load_config()
# the dashboard's choice (roundSources), else the default sweep
params["sources"] = params.get("roundSources") or ["greenhouse", "lever", "ashby", "smartrecruiters", "recruitee", "breezy", "bamboohr",
                     "workable", "workable_search",   # workable_search: every remote role located in India
                     "jobgether",                     # India-eligible roles that link to the employer's own form
                     "remoterocketship",              # newest remote roles open to India, per title filter
                     "indeed",                        # job-site search: postings on Lever / Greenhouse / ... forms
                     "hn_hiring",                     # Hacker News "Who is hiring?": new company boards
                     "vc_boards"]                     # VC portfolio job boards (vc_boards.py): new company boards
# job-site searches look at the last week: a round runs twice a day and older postings are already in the store
# (or closed); "all time" returned mostly known ones. A config "roundDate" (24 hours / week / month / all time) overrides.
params["date"] = {k: k == (params.get("roundDate") or "week") for k in cej.DATE_TO_HOURS}
c = cej.ExternalJobCollector(params)   # no cap — every board
boards = sum(len(c.ats_companies.get(s, [])) for s in params["sources"] if isinstance(c.ats_companies.get(s), list))
print(f"[collect] {boards} boards | filter={params.get('jobFitModel')} loc={c.location_keywords}")
records, stats = c.collect()
c.save(records)
print("[collect] STATS:", stats)
print("[collect] TOTAL in store now:", len(records))
# office / hybrid roles are applied to only when relevant: judge the new ones now, so this
# round's "new" workers can take the ones that pass (office_fit.py)
try:
    import office_fit
    office_fit.main([])
except Exception as e:                     # never let the check stop a round: unjudged office roles simply wait
    print(f"[office_fit] skipped: {type(e).__name__}: {str(e)[:150]}")
