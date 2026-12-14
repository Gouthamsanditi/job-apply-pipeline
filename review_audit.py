#!/usr/bin/env python3
"""Summarize the AI job-fit filter's decisions for accuracy monitoring.

Reads ai_filter_audit.csv (every APPLY/SKIP verdict) and reports: pass rate,
breakdown by source (inferred from the apply URL), a sample of APPLYs, and the
SKIPs whose titles strongly match the target profile (candidate false-negatives
worth eyeballing).

Usage: python review_audit.py [path-to-audit.csv]
"""
import csv
import re
import sys
from collections import Counter

AUDIT = sys.argv[1] if len(sys.argv) > 1 else "ai_filter_audit.csv"

SOURCE_BY_HOST = [
    ("greenhouse.io", "greenhouse"), ("lever.co", "lever"), ("ashbyhq.com", "ashby"),
    ("remotive.com", "remotive"), ("remoteok", "remoteok"), ("indeed.com", "indeed"),
    ("workday", "workday"), ("myworkdayjobs", "workday"),
]
STRONG_TITLE = re.compile(
    r"\b(ai engineer|ml engineer|machine learning engineer|applied scientist|"
    r"ai/ml|llm|applied ai|ai application|agentic|member of technical staff|"
    r"forward deployed|research engineer)\b", re.I)


def infer_source(url):
    u = (url or "").lower()
    for host, name in SOURCE_BY_HOST:
        if host in u:
            return name
    return "other"


def main():
    try:
        rows = list(csv.DictReader(open(AUDIT, encoding="utf-8")))
    except FileNotFoundError:
        print(f"No audit file at {AUDIT} — run a collection with the AI filter on first.")
        return

    ap = [r for r in rows if r["verdict"] == "APPLY"]
    sk = [r for r in rows if r["verdict"] == "SKIP"]
    total = len(rows)
    print("=" * 64)
    print(f"AI FILTER AUDIT — {AUDIT}")
    print("=" * 64)
    print(f"Judged: {total} | APPLY: {len(ap)} | SKIP: {len(sk)} | "
          f"pass rate: {100*len(ap)/max(1,total):.1f}%")

    print("\nPass rate by source (inferred from URL):")
    by_src_total = Counter(infer_source(r["url"]) for r in rows)
    by_src_apply = Counter(infer_source(r["url"]) for r in ap)
    for src, n in by_src_total.most_common():
        a = by_src_apply.get(src, 0)
        print(f"  {src:12} {a:4}/{n:<5} APPLY ({100*a/max(1,n):4.1f}%)")

    print("\nSample APPLYs (most recent 12):")
    for r in ap[-12:]:
        print(f"  + {r['title'][:46]:46} @ {r['company'][:22]}")

    fn = [r for r in sk if STRONG_TITLE.search(r["title"] or "")]
    print(f"\nSKIPs with strong target titles ({len(fn)}) — eyeball for false negatives:")
    for r in fn[:20]:
        print(f"  - {r['title'][:50]:50} @ {r['company'][:20]}")
    print("=" * 64)


if __name__ == "__main__":
    main()
