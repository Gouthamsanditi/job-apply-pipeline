#!/usr/bin/env python3
"""
Tests for collect_external_jobs.py (logged-out multi-board collector).

Offline tests monkeypatch JobSpy's scrape_jobs with a synthetic DataFrame so the
filtering / dedupe / JSON-shape logic is verified deterministically with no
network. A final optional live smoke test does one tiny Indeed scrape.
"""
import json
import os
import sys
import tempfile

import pandas as pd

import collect_external_jobs as cej
from collect_external_jobs import ExternalJobCollector


def base_params(out_dir, **overrides):
    p = {
        "positions": ["Software Engineer"],
        "locations": ["Remote"],
        "distance": 25,
        "remote": True,
        "jobTypes": {"full-time": True, "contract": False},
        "date": {"month": True},
        "companyBlacklist": ["EvilCorp"],
        "titleBlacklist": ["senior"],
        "outputFileDirectory": out_dir,
        "resultsWantedPerSearch": 10,
        "sources": ["indeed"],
        "evaluateJobFit": False,
        "enableCompanySizeFilter": False,
    }
    p.update(overrides)
    return p


def synthetic_df():
    return pd.DataFrame([
        # kept: real external URL
        {"id": "in-1", "title": "Software Engineer", "company": "Acme",
         "location": "Remote", "date_posted": "2026-06-20", "is_remote": True,
         "job_level": "entry level", "company_num_employees": "201-500",
         "job_url_direct": "https://acme.applytojob.com/apply/abc",
         "job_url": "https://indeed.com/viewjob?jk=1", "company_url": "https://acme.com",
         "company_url_direct": "https://acme.com", "description": "Build cool things."},
        # dropped: no external url (Easy-Apply-like)
        {"id": "in-2", "title": "Backend Engineer", "company": "Beta",
         "location": "Remote", "date_posted": "2026-06-19", "is_remote": True,
         "job_level": "entry level", "company_num_employees": "51-200",
         "job_url_direct": None, "job_url": "https://indeed.com/viewjob?jk=2",
         "company_url": "https://beta.com", "company_url_direct": None,
         "description": "..."},
        # dropped: company blacklisted
        {"id": "in-3", "title": "Platform Engineer", "company": "EvilCorp",
         "location": "Remote", "date_posted": "2026-06-18", "is_remote": True,
         "job_level": "entry level", "company_num_employees": "1001-5000",
         "job_url_direct": "https://evilcorp.lever.co/apply/x",
         "job_url": "https://indeed.com/viewjob?jk=3", "company_url": "https://evil.com",
         "company_url_direct": None, "description": "..."},
        # dropped: title blacklisted ("senior")
        {"id": "in-4", "title": "Senior Software Engineer", "company": "Gamma",
         "location": "Remote", "date_posted": "2026-06-17", "is_remote": True,
         "job_level": "mid-senior level", "company_num_employees": "11-50",
         "job_url_direct": "https://gamma.greenhouse.io/apply/y",
         "job_url": "https://indeed.com/viewjob?jk=4", "company_url": "https://gamma.com",
         "company_url_direct": None, "description": "..."},
        # dropped: duplicate of in-1 by (company,title)
        {"id": "in-5", "title": "software engineer", "company": "acme",
         "location": "Remote", "date_posted": "2026-06-16", "is_remote": True,
         "job_level": "entry level", "company_num_employees": "201-500",
         "job_url_direct": "https://acme.applytojob.com/apply/DIFFERENT",
         "job_url": "https://indeed.com/viewjob?jk=5", "company_url": "https://acme.com",
         "company_url_direct": None, "description": "dup"},
        # kept: another real external URL
        {"id": "in-6", "title": "ML Engineer", "company": "Delta",
         "location": "Remote", "date_posted": "2026-06-15", "is_remote": True,
         "job_level": "entry level", "company_num_employees": "5001-10000",
         "job_url_direct": "https://delta.workday.com/apply/z",
         "job_url": "https://indeed.com/viewjob?jk=6", "company_url": "https://delta.com",
         "company_url_direct": "https://delta.com", "description": "ML role"},
    ])


def patch_scrape(monkeypatch_value):
    """Replace cej.scrape_jobs with a function returning the given DataFrame once."""
    calls = {"n": 0}

    def fake_scrape_jobs(**kwargs):
        calls["n"] += 1
        # Only return rows on the first call to keep dedupe assertions simple.
        return monkeypatch_value if calls["n"] == 1 else monkeypatch_value.iloc[0:0]

    cej.scrape_jobs = fake_scrape_jobs
    return calls


def test_filtering_and_json():
    print("\n[1] filtering, dedupe, blacklist, JSON shape")
    original = cej.scrape_jobs
    try:
        patch_scrape(synthetic_df())
        with tempfile.TemporaryDirectory() as d:
            c = ExternalJobCollector(base_params(d))
            records, stats = c.collect()
            c.save(records)

            kept_titles = sorted(r["title"] for r in records)
            assert kept_titles == ["ML Engineer", "Software Engineer"], kept_titles
            assert stats["kept"] == 2, stats
            assert stats["no_external_url"] == 1, stats
            assert stats["blacklisted"] == 2, stats   # EvilCorp + "Senior"
            assert stats["duplicate"] == 1, stats

            # JSON file written and well-formed
            with open(c.json_output_file, encoding="utf-8") as f:
                data = json.load(f)
            assert len(data) == 2
            r0 = next(r for r in data if r["title"] == "Software Engineer")
            assert r0["external_apply_url"] == "https://acme.applytojob.com/apply/abc"
            for required in ("external_apply_url", "company", "source", "search_term", "description"):
                assert required in r0
            print(f"    OK  kept={stats['kept']} stats={stats}")
    finally:
        cej.scrape_jobs = original


def test_config_mapping():
    print("\n[2] config -> JobSpy param mapping")
    with tempfile.TemporaryDirectory() as d:
        c = ExternalJobCollector(base_params(d, jobTypes={"contract": True},
                                             date={"24 hours": True}))
        assert c.job_type == "contract", c.job_type
        assert c.hours_old == 24, c.hours_old
        c2 = ExternalJobCollector(base_params(d, date={"all time": True}))
        assert c2.hours_old is None
        # unsupported source falls back to indeed
        c3 = ExternalJobCollector(base_params(d, sources=["monster"]))
        assert c3.sources == ["indeed"], c3.sources
        print(f"    OK  job_type/hours_old/source-fallback mapped correctly")


def test_company_size_from_count():
    print("[3] company-size filter uses scraped employee count (no page visits)")
    original = cej.scrape_jobs
    try:
        patch_scrape(synthetic_df())
        with tempfile.TemporaryDirectory() as d:
            # Only keep 'large' (501-1000) and 'enterprise' (5001-10000).
            c = ExternalJobCollector(base_params(
                d, enableCompanySizeFilter=True,
                companySizeFilter={"enterprise": True}))
            records, stats = c.collect()
            # Acme is 201-500 (mediumLarge) -> filtered out; Delta is 5001-10000 -> kept
            kept = [r["company"] for r in records]
            assert kept == ["Delta"], kept
            assert stats["size_filtered"] >= 1
            print(f"    OK  size filter kept={kept} stats.size_filtered={stats['size_filtered']}")
    finally:
        cej.scrape_jobs = original


def test_live_indeed_smoke():
    print("[4] LIVE Indeed smoke (tiny, logged-out)")
    try:
        with tempfile.TemporaryDirectory() as d:
            c = ExternalJobCollector(base_params(d, resultsWantedPerSearch=5,
                                                 locations=["United States"]))
            records, stats = c.collect()
            print(f"    raw={stats['raw']} kept={stats['kept']} no_url={stats['no_external_url']}")
            assert stats["raw"] > 0, "Indeed returned nothing (network/block?)"
            if records:
                print(f"    sample: {records[0]['company']} -> {records[0]['external_apply_url'][:70]}")
            print("    OK  live Indeed reachable, external URLs extracted" if records
                  else "    WARN reachable but 0 external URLs this run")
    except Exception as e:
        print(f"    WARN live smoke skipped/failed: {type(e).__name__}: {e}")


def run():
    print("=" * 64)
    print("collect_external_jobs.py — TESTS")
    print("=" * 64)
    offline = [test_filtering_and_json, test_config_mapping, test_company_size_from_count]
    passed = 0
    for t in offline:
        try:
            t()
            passed += 1
        except AssertionError as e:
            print(f"    FAIL {t.__name__}: {e}")
        except Exception as e:
            import traceback
            print(f"    ERROR {t.__name__}: {e}")
            traceback.print_exc()
    print(f"\nOffline: {passed}/{len(offline)} passed")
    if "--live" in sys.argv:
        test_live_indeed_smoke()
    print("=" * 64)
    return passed == len(offline)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
