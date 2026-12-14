# job-apply-pipeline

A pipeline that collects job postings from public company job boards, filters them with an LLM against a
résumé, and fills application forms in a real browser. Deterministic rules answer most form questions, a
second model checks every filled form before anything is sent, and anything uncertain is handed back to a
person.

![Dashboard](docs/dashboard.png)

## What it does

1. **Collect.** Pulls postings without logging in to any job site: Greenhouse, Lever, Ashby, Workable,
   SmartRecruiters, Recruitee and Breezy board APIs, plus Indeed (via `python-jobspy`), Remotive, RemoteOK,
   Hacker News "Who is hiring?" threads and a few aggregator boards. New company boards found in postings are
   checked and added to the board list automatically.
2. **Filter.** An LLM reads each posting next to the candidate's résumé and a plain-text rubric from the
   config, and answers APPLY or SKIP. Office / hybrid roles also get a location check against the cities the
   candidate will work in.
3. **Fill.** For each kept role the form is opened over the Chrome DevTools Protocol and filled at human
   typing pace. A rule engine (`gh_fastpath.py`, about 190 regression tests) answers identity, location, work
   authorization, pay, notice period, EEO and consent questions from the config. Free-text questions go to an
   answer model that writes from the résumé.
4. **Verify.** Every filled form is read back from the page and checked by a separate model and a set of hard
   gates (wrong field, made-up facts, pay that contradicts the config). A form that fails is held, not sent.
5. **Hand off.** CAPTCHAs are never solved by the pipeline. Forms that need one, and questions only the
   candidate can answer, wait in the dashboard's Questions tab.
6. **Review.** `answer_review.py` reviews sent applications for wrong or robotic answers after the fact, and
   `inbox_watch.py` reads the mailbox for application confirmations.

## Sample output

The rule engine runs fully offline. `examples/demo_answers.py` asks it a few common form questions for the
fictional candidate in `fixtures/config.test.yaml`:

```
$ python examples/demo_answers.py
[Bengaluru, India] What is your current CTC?
    -> INR 17,00,000 (17 LPA) per annum in cash: INR 16,00,000 fixed + INR 1,00,000 variable   (rule:salary)
[Bengaluru, India] Expected CTC (in LPA)
    -> 31   (rule:salary)
[Remote - US] Are you legally authorized to work in the United States?
    -> No   (rule:work-auth)
[Hyderabad, India] Are you willing to work from our Hyderabad office 3 days a week?
    -> Yes   (rule:location)
[Remote] How many years of Python experience do you have?
    -> (left for the candidate / the answer model)
[Remote] What is your CGPA?
    -> 8.1 / 10 (CGPA)   (rule:education)
```

## How to run

Requires Python 3.11+ and Google Chrome (for filling forms).

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp config.example.yaml config.yaml      # config.yaml is git-ignored: your keys and details stay local
```

Fill in `config.yaml` (API keys, your details, résumé paths, job preferences). [SETUP.md](SETUP.md) walks
through every section. Then:

```bash
python dashboard_app/server.py          # local dashboard at http://127.0.0.1:8765
python collect_external_jobs.py         # or: collect from the command line
python gh_filler.py --help              # fill forms (fill-only by default; nothing is submitted)
```

Run the tests (offline, no keys needed):

```bash
pip install pytest
python -m pytest test_fastpath_rules.py test_external_jobs.py
```

## Project layout

| Path | What it is |
| --- | --- |
| `collect_external_jobs.py` | Collector: board APIs, Indeed, remote boards, HN threads; dedup and job store |
| `ai_fit.py`, `office_fit.py` | LLM fit filter and the office-location check |
| `gh_filler.py` | Form filler for Greenhouse, Ashby, Lever, Workable and others, over raw CDP |
| `gh_fastpath.py` | Rule engine that answers form questions, plus the pre-submit verifier |
| `apply_with_browser_use.py` | Fallback agent (browser-use) for forms without a dedicated filler |
| `answer_review.py`, `inbox_watch.py` | After-the-fact answer review; mailbox confirmations |
| `dashboard_app/` | Local web dashboard (standard library HTTP server + one HTML page) |
| `_runners/` | Scripts that run collection and apply rounds in parallel lanes |
| `statelock.py`, `events.py` | File locking across parallel workers; the activity log |
| `fixtures/` | A fictional candidate's config and résumé, used by the tests and the demo |

## Notes

- The pay, work-authorization and location rules assume a candidate based in India (INR figures, LPA
  formats, Indian work authorization). Other regions need those rules adjusted.
- Automating applications can conflict with some sites' terms of service. Keep it in fill-only mode until you
  have checked the answers, keep a person in the loop, and do not mass-apply.

## Tech stack

Python 3.11, Chrome DevTools Protocol, OpenAI and Anthropic APIs, browser-use (optional), python-jobspy,
pandas, PyYAML, pypdf, pytest.

## License

MIT. See [LICENSE](LICENSE).
