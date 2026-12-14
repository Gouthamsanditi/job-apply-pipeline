#!/usr/bin/env python3
"""Collect from just the named sources (e.g. `jobgether workable_search`) — quick top-ups between full sweeps.
Same store, dedup, India pre-filter and fit filter as collect_more.py."""
import os, sys
GO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # the pipeline folder, wherever it lives
sys.path.insert(0, GO); os.chdir(GO)
import collect_external_jobs as cej

params = cej.load_config()
params["sources"] = sys.argv[1:] or ["jobgether"]
c = cej.ExternalJobCollector(params)
print(f"[collect] sources={params['sources']} | filter={params.get('jobFitModel')}")
records, stats = c.collect()
c.save(records)
print("[collect] STATS:", stats)
print("[collect] TOTAL in store now:", len(records))
