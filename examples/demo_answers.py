#!/usr/bin/env python3
"""Offline demo: how the rule engine (gh_fastpath.Resolver) answers common application-form questions for the
fictional candidate in fixtures/config.test.yaml. No network, no browser, no LLM calls.

    python examples/demo_answers.py
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import yaml                                    # noqa: E402
import gh_fastpath as g                        # noqa: E402

g.load_known_answers = lambda: {}              # rules only: no stored answers
cfg = yaml.safe_load(open(os.path.join(ROOT, "fixtures", "config.test.yaml")))
resume = open(os.path.join(ROOT, "fixtures", "resume.txt")).read()

QUESTIONS = [
    # (job location, question, options or None)
    ("Bengaluru, India", "What is your current CTC?", None),
    ("Bengaluru, India", "Expected CTC (in LPA)", None),
    ("Bengaluru, India", "What is your notice period?", None),
    ("Remote - US", "Are you legally authorized to work in the United States?", ["Yes", "No"]),
    ("Remote - India", "Will you now or in the future require visa sponsorship?", ["Yes", "No"]),
    ("Hyderabad, India", "Are you willing to work from our Hyderabad office 3 days a week?", ["Yes", "No"]),
    ("Remote", "How many years of Python experience do you have?", None),
    ("Remote", "What is your CGPA?", None),
    ("Remote", "Pronouns", ["He/Him", "She/Her", "They/Them", "Prefer not to say"]),
]

for loc, q, opts in QUESTIONS:
    kind = "multi_value_single_select" if opts else "input_text"
    r = g.Resolver(cfg, {"location": loc, "company": "Example Co", "title": "Software Engineer"}, resume)
    a = r.resolve(g.Field("q", q, kind, True, list(opts or []), "question"))
    value = "(left for the candidate / the answer model)" if a is None or a.value in ("", None, []) else a.value
    print(f"[{loc}] {q}\n    -> {value}" + (f"   ({a.source})" if a is not None and a.value else ""))
