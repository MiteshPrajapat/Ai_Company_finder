"""Opt-in, read-only checks against official public ATS job-board APIs.

Run with RUN_PUBLIC_PORTAL_LIVE=1. One GET per board; results depend on the
boards' current postings, so the assertions only require a parseable response.
"""

import os
import time

import pytest

from scrapers.ats_feeds import detect_platform, fetch_feed_jobs

BOARDS = [
    ("https://boards.greenhouse.io/airbnb", "greenhouse"),
    ("https://jobs.lever.co/palantir", "lever"),
    ("https://jobs.ashbyhq.com/ramp", "ashby"),
    ("https://careers.smartrecruiters.com/Visa", "smartrecruiters"),
]


@pytest.mark.skipif(os.getenv("RUN_PUBLIC_PORTAL_LIVE") != "1", reason="requires explicit public network opt-in")
@pytest.mark.parametrize("url,platform", BOARDS)
def test_official_public_feed(url, platform):
    detected, token = detect_platform(url)
    assert detected == platform and token
    started = time.perf_counter()
    jobs = fetch_feed_jobs(platform, token, timeout=20)
    elapsed = round(time.perf_counter() - started, 2)
    sample = jobs[0] if jobs else None
    print({"platform": platform, "token": token, "jobs": None if jobs is None else len(jobs), "seconds": elapsed,
           "sample": sample and {"title": sample.title, "url": sample.job_url, "location": sample.location,
                                 "has_description": bool(sample.description), "posted": sample.posted_date}})
    if jobs is None:
        pytest.skip(f"{platform} board '{token}' unavailable (HTTP error or moved)")
    assert all(job.title and job.job_url.startswith("https://") for job in jobs)
