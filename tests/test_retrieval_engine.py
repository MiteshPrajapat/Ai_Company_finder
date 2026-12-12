"""Multi-level retrieval: complete DOM parsing, HTTP/crawl levels, tabs, accordions, same-URL
browser state, shared-URL job identity, discovery vs. filtering diagnostics.

Controlled fixtures only (tests/fixtures), an offline fetcher, a stateful fake browser and
temporary SQLite databases. No network, real browser, e-mail or model calls.
"""

import json
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from selenium.webdriver.common.by import By

from config.settings import settings
from core.ai import career_agent
from core.ai.career_agent import (BrowserAction, BrowserTools, CareerAgent, SearchOutcome, classify_click,
                                  control_kind, page_key)
from core.ai.portal_memory import PortalMemory
from core.ai.search_intent import SearchIntent
from core.enrichment_manager import EnrichmentManager
from core.job_matcher import JobMatcher
from core.retrieval import http_fetcher
from core.retrieval.dom_parser import scan_document
from core.retrieval.http_fetcher import HttpFetcher, decode_html
from core.retrieval.link_crawler import crawl, score_link
from core.retrieval.retrieval_engine import IntelligentWebRetrievalEngine
from core.workflow_manager import WorkflowManager
from database.database import Database
from database.models import Company, Job, SearchSession
from database.repositories import CompaniesRepository, ContactsRepository, JobsRepository
from notifications.identity import fingerprint
from retrieval_fakes import FakeFetcher, LiveBrowser, accordion_page, fixture, make_lazy
from scrapers import ats_feeds
from scrapers.careers import CareersScraper

REAL_FETCH = http_fetcher.HttpFetcher.fetch   # captured before the autouse "no network" fixture replaces it

ACC_URL = "https://northwind.example/career.html"
TAB_URL = "https://bluepeak.example/careers.html"
ACC_TITLES = ["Business Analyst", "JAVA Developer", "Sales & Marketing Executive", "Unity game Developer"]
TAB_TITLES = ["Robotics Developer", "Web Designer", "PHP Developer", "HR Executive"]
TAB_PANELS = ["robotics-developer", "web-designer", "php-dev", "hr-executive"]
APPLY_URL = "https://apply.bluepeak.example/careers/bluepeak"


@pytest.fixture
def public(monkeypatch):
    monkeypatch.setattr(career_agent, "public_url", lambda url: url.startswith("https://"))
    monkeypatch.setattr(career_agent.time, "sleep", lambda _delay: None)
    monkeypatch.setattr(career_agent, "configured_model", lambda: None)


def _site(tmp_path, pages, website, career=None, http=None, source="homepage_link", name="acme", **browser_options):
    """EnrichmentManager wired to a temp DB, a stateful fake browser and an offline fetcher."""
    db = Database(str(tmp_path / f"{name}.db"))
    companies, jobs = CompaniesRepository(db), JobsRepository(db)
    company = Company(company_key=name, name=name.title(), normalized_name=name, website_url=website)
    company.id = companies.upsert(company)
    browser = LiveBrowser(pages, **browser_options)
    manager = EnrichmentManager(companies_repo=companies, jobs_repo=jobs, contacts_repo=ContactsRepository(db),
                                browser_manager=browser)
    manager.website_checker.check_liveness = lambda url: ("LIVE", url, '<a href="/careers">Careers</a>')
    manager.website_checker.detect_company_type_and_meta = lambda html, typ: {}
    manager.careers_scraper.discover_career_url = lambda **kwargs: (career, source if career else None)
    fetcher = FakeFetcher(pages if http is None else http)
    manager.__dict__["_retrieval_engine"] = IntelligentWebRetrievalEngine(manager.careers_scraper, fetcher=fetcher)
    return SimpleNamespace(db=db, company=company, manager=manager, jobs=jobs, companies=companies,
                           browser=browser, driver=browser.driver, fetcher=fetcher)


def _enrich(site, profession, **options):
    site.manager.enrich_company(site.company, JobMatcher(profession=profession), enrich_linkedin_website=False,
                                **options)
    return site.manager.last_report


def _agent(pages, url, profession="All", model=None, **browser_options):
    browser = LiveBrowser(pages, **browser_options)
    agent = CareerAgent(browser, model=model, deterministic=True, max_steps=30)
    return agent.run(url, "Acme", profession), browser.driver


# ============================================================================ complete DOM parsing
def test_collapsed_accordion_vacancies_are_read_without_clicking():
    scan = scan_document(accordion_page(), ACC_URL)
    assert [section.title for section in scan.sections] == ACC_TITLES
    by_title = {section.title: section for section in scan.sections}
    assert by_title["Business Analyst"].hidden is False and by_title["JAVA Developer"].hidden is True
    assert by_title["JAVA Developer"].experience == "4 - 5 Years"
    assert "Spring, Hibernate" in by_title["JAVA Developer"].requirements
    assert "Unity 3D" in by_title["Unity game Developer"].requirements
    # each vacancy keeps its own fields
    assert "Java" not in by_title["Business Analyst"].requirements
    assert scan.counts["accordions"] == 4 and not scan.pending
    # the application-form tabs are tabs, but never vacancy sources
    assert [tab["relevant"] for tab in scan.tabs] == [False, False]


def test_menu_links_forms_and_marketing_text_are_not_vacancies():
    scraper = CareersScraper()
    jobs = scraper.extract_jobs(ACC_URL, 1, JobMatcher(profession="All"), html_content=accordion_page())
    titles = [job.title for job in jobs]
    assert titles == ACC_TITLES
    assert not any("Hire" in title or "Hiring" in title or "SUBMIT" in title.upper() for title in titles)
    # options of the application form's "Job Title" dropdown are not openings
    assert "PHP Developer" not in titles and "Python Developer" not in titles


def test_inactive_tab_vacancies_are_read_with_their_own_fields():
    scan = scan_document(fixture("tabbed_careers.html"), TAB_URL)
    assert [section.title for section in scan.sections] == TAB_TITLES   # "NEW" badge is not part of a title
    robotics, designer, php, hr = scan.sections
    assert all(section.tab == "Current Openings" and section.hidden for section in scan.sections)
    assert (robotics.location, robotics.employment_type) == ("Jaipur", "Full-Time")
    assert "30,000" in robotics.salary and "70,000" in robotics.salary
    assert designer.location == "Jaipur / Gurgaon" and designer.salary is None      # no salary leaks from a sibling
    assert php.salary is None and "10,000" in hr.salary and hr.employment_type is None
    assert [section.openings for section in scan.sections] == ["2 Vacancies", "3 Vacancies", "4 Vacancies", "1 Vacancy"]
    assert all(section.apply_url == APPLY_URL for section in scan.sections)
    assert "Laravel" in php.requirements and "robotic" in robotics.description.lower()
    tabs = {tab["label"]: tab for tab in scan.tabs}
    assert tabs["Our Culture"]["active"] and not tabs["Current Openings"]["active"]
    assert tabs["Current Openings"]["relevant"] and not tabs["Hiring Process"]["relevant"]


def test_testimonials_internship_headings_and_stale_markup_are_excluded():
    scraper = CareersScraper()
    jobs = scraper.extract_jobs(TAB_URL, 1, JobMatcher(profession="All"), html_content=fixture("tabbed_careers.html"))
    titles = [job.title for job in jobs]
    assert titles == TAB_TITLES
    for junk in ("Asha Verma", "UI/UX Designer Intern", "Senior Software Engineer", "Software Development",
                 "Human Resources", "Job Summary", "Requirements", "Apply", "Current Openings", "Dotnet Developer"):
        assert junk not in titles
    rejected = {item["title"]: item for item in scraper.last_discovery["rejected"]}
    assert rejected["Dotnet Developer"]["stage"] == "validation" and "expired" in rejected["Dotnet Developer"]["reason"]


@pytest.mark.parametrize("markup,expected", [
    # native <details>/<summary>
    ('<h2>Open positions</h2><details><summary>Data Engineer</summary><p>Experience: 2-4 years. '
     'Responsibilities: build pipelines in Python and SQL. Location: Pune</p></details>'
     '<details><summary>QA Analyst</summary><p>Experience: 1-3 years. Requirements: manual and automation '
     'testing skills. Location: Pune</p></details>', ["Data Engineer", "QA Analyst"]),
    # Bootstrap 5 attributes
    ('<h2>Current openings</h2><div class="accordion"><div class="accordion-item"><h3><button '
     'data-bs-toggle="collapse" data-bs-target="#j1" aria-expanded="false">Android Developer</button></h3>'
     '<div id="j1" class="accordion-collapse collapse"><p>Experience: 2+ years. Skills required: Kotlin, '
     'Jetpack Compose. Location: Indore</p></div></div></div>', ["Android Developer"]),
    # ARIA-only tabs (no framework attributes): the hidden panel holds the vacancies
    ('<div role="tablist"><button role="tab" aria-selected="true" aria-controls="p1">About</button>'
     '<button role="tab" aria-selected="false" aria-controls="p2">Open Positions</button></div>'
     '<div id="p1" role="tabpanel"><p>We build software.</p></div>'
     '<div id="p2" role="tabpanel" hidden><h3>DevOps Engineer</h3><p>Experience: 3-5 years</p>'
     '<p>Responsibilities: run CI/CD and Kubernetes clusters. Location: Remote</p></div>', ["DevOps Engineer"]),
    # headings without links
    ('<section><h2>We are hiring</h2><h3>Graphic Designer</h3><p>Experience: 1-2 years. Skills required: '
     'Photoshop, Illustrator.</p><h3>Content Writer</h3><p>Experience: 0-1 years. Requirements: excellent '
     'written English.</p></section>', ["Graphic Designer", "Content Writer"]),
    # table of vacancies
    ('<h2>Job openings</h2><table><tr><th>Position</th><th>Experience</th><th>Location</th></tr>'
     '<tr><td>Flutter Developer</td><td>2-4 years</td><td>Jaipur</td></tr>'
     '<tr><td>Project Manager</td><td>5+ years</td><td>Jaipur</td></tr></table>',
     ["Flutter Developer", "Project Manager"]),
])
def test_generic_vacancy_structures(markup, expected):
    scan = scan_document(f"<html><body>{markup}</body></html>", "https://acme.example/careers")
    assert [section.title for section in scan.sections] == expected
    assert all(section.experience for section in scan.sections)


def test_service_and_marketing_blocks_are_not_vacancies():
    html = ('<section class="services"><h2>Our Services</h2><h3>Web Development</h3><p>We deliver web '
            'applications with 10 years of experience for global clients.</p><h3>Hire Dedicated Developers</h3>'
            '<p>Skilled developers for your requirements.</p></section>'
            '<section><h3>Mobile App Designer Tools</h3><p>A product for designers.</p></section>')
    scraper = CareersScraper()
    assert scraper.extract_jobs("https://acme.example/", 1, JobMatcher(profession="All"), html_content=html) == []
    assert scraper.last_discovery["discovered"] == []


def test_empty_interactive_sections_are_reported_as_pending():
    html, _lazy = make_lazy(fixture("tabbed_careers.html"), ["pills-profile"])
    scan = scan_document(html, TAB_URL)
    assert scan.sections == []
    assert {"kind": "tab", "label": "Current Openings", "target": "pills-profile"} in scan.pending
    scraper = CareersScraper()
    jobs = scraper.extract_jobs(TAB_URL, 1, JobMatcher(profession="All"), html_content=html)
    assessment = scraper.assess_completeness(html, jobs, TAB_URL, discovered=0, scan=scraper.last_scan)
    assert not assessment["complete"] and any("unexplored" in reason for reason in assessment["reasons"])


def test_completeness_uses_listing_totals_not_per_vacancy_headcounts():
    scraper = CareersScraper()
    html = fixture("tabbed_careers.html")
    jobs = scraper.extract_jobs(TAB_URL, 1, JobMatcher(profession="PHP Developer"), html_content=html)
    assert [job.title for job in jobs] == ["PHP Developer"]
    # "4 Vacancies" on one card is a head-count, not a listing total: 1 relevant of 4 discovered is complete
    assert scraper.assess_completeness(html, jobs, TAB_URL, discovered=4, scan=scraper.last_scan)["complete"]
    listing = ('<p>Showing 12 jobs</p><div class="job-card"><a href="/jobs/1">PHP Developer</a></div>'
               '<div class="job-card"><a href="/jobs/2">PHP Developer II</a></div>')
    jobs = scraper.extract_jobs("https://acme.example/jobs", 1, JobMatcher(profession="PHP Developer"),
                                html_content=listing)
    assessment = scraper.assess_completeness(listing, jobs, "https://acme.example/jobs",
                                             discovered=len(scraper.last_discovery["discovered"]))
    assert not assessment["complete"] and assessment["visible_count"] == 12


# ============================================================================ job identity & persistence
def test_jobs_on_one_page_have_distinct_identities():
    scraper = CareersScraper()
    jobs = scraper.extract_jobs(ACC_URL, 7, JobMatcher(profession="All"), html_content=accordion_page())
    assert {job.job_url for job in jobs} == {ACC_URL} and all(job.url_shared for job in jobs)
    assert len({job.dedupe_key() for job in jobs}) == 4
    prints = {fingerprint({"company_id": 7, "title": job.title, "job_url": job.job_url, "url_shared": True})
              for job in jobs}
    assert len(prints) == 4
    # an individual job URL still identifies a job on its own
    own = {"company_id": 7, "job_url": "https://acme.example/jobs/1"}
    assert fingerprint({**own, "title": "A"}) == fingerprint({**own, "title": "A (updated)"})


@pytest.mark.parametrize("shared_url", [TAB_URL, APPLY_URL])
def test_shared_url_jobs_are_saved_as_separate_rows_and_stay_stable(tmp_path, shared_url):
    db = Database(str(tmp_path / "jobs.db"))
    company_id = CompaniesRepository(db).upsert(Company(company_key="bp", name="Bluepeak", normalized_name="bluepeak"))
    repo = JobsRepository(db)

    def save():
        for title in TAB_TITLES:
            job = Job(company_id=company_id, title=title, job_url=shared_url, source="career_portal")
            job.url_shared = True
            repo.upsert(job)

    save()
    save()   # a repeated search must update the same rows
    saved = repo.get_by_company(company_id)
    assert sorted(job.title for job in saved) == sorted(TAB_TITLES)
    assert {job.job_url for job in saved} == {shared_url}


def test_rows_collapsed_by_an_older_version_do_not_break_new_saves(tmp_path):
    """Earlier versions merged every vacancy of a page into one row keyed by the shared URL."""
    db = Database(str(tmp_path / "legacy.db"))
    company_id = CompaniesRepository(db).upsert(Company(company_key="bp", name="Bluepeak", normalized_name="bluepeak"))
    repo = JobsRepository(db)
    repo.upsert(Job(company_id=company_id, title="Web Designer", job_url=APPLY_URL, source="career_portal"))
    for title in TAB_TITLES:
        job = Job(company_id=company_id, title=title, job_url=APPLY_URL, source="career_portal")
        job.url_shared = True
        repo.upsert(job)                      # must not raise UNIQUE(company_id, title, job_url)
    assert sorted(job.title for job in repo.get_by_company(company_id)) == sorted(TAB_TITLES)


def test_existing_databases_gain_the_discovery_columns(tmp_path):
    path = str(tmp_path / "old.db")
    Database(path).get_connection().close()
    conn = sqlite3.connect(path)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(companies)")}
    assert {"discovery_outcome", "jobs_discovered"} <= columns
    conn.execute("ALTER TABLE companies DROP COLUMN discovery_outcome")
    conn.execute("ALTER TABLE companies DROP COLUMN jobs_discovered")
    conn.execute("INSERT INTO companies(company_key, name, normalized_name) VALUES('old', 'Old Co', 'old co')")
    conn.commit()
    conn.close()
    db = Database(path)                       # reopening migrates in place and keeps the data
    company = CompaniesRepository(db).get_by_id(1)
    assert company.name == "Old Co" and company.discovery_outcome is None and company.discovery_note() == ""


# ============================================================================ HTTP retrieval level
def _http(monkeypatch, handler, **options):
    monkeypatch.setattr(HttpFetcher, "fetch", REAL_FETCH)
    fetcher = HttpFetcher(validate=lambda url: url.startswith("https://") and "internal" not in url,
                          min_interval=0, **options)
    fetcher._client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    return fetcher


def test_http_fetch_validates_every_redirect_hop(monkeypatch):
    def handler(request):
        path = request.url.path
        if path == "/start":
            return httpx.Response(302, headers={"location": "/careers"})
        if path == "/careers":
            return httpx.Response(200, headers={"content-type": "text/html"}, text="<h1>Careers</h1>")
        if path == "/to-private":
            return httpx.Response(302, headers={"location": "https://internal.example/admin"})
        if path == "/loop":
            return httpx.Response(302, headers={"location": "/loop"})
        return httpx.Response(404)

    fetcher = _http(monkeypatch, handler)
    ok = fetcher.fetch("https://acme.example/start")
    assert ok.ok and ok.url == "https://acme.example/careers" and "Careers" in ok.html
    blocked = fetcher.fetch("https://acme.example/to-private")
    assert not blocked.ok and "blocked" in blocked.error
    assert fetcher.fetch("https://acme.example/loop").error == "too many redirects"
    assert fetcher.fetch("http://acme.example/start").error.startswith("blocked")


def test_http_fetch_limits_type_size_retries_and_cancellation(monkeypatch):
    calls = {"flaky": 0}

    def handler(request):
        path = request.url.path
        if path == "/file.json":
            return httpx.Response(200, headers={"content-type": "application/json"}, text="{}")
        if path == "/huge":
            return httpx.Response(200, headers={"content-type": "text/html"}, content=b"x" * (http_fetcher.MAX_BYTES + 10))
        if path == "/flaky":
            calls["flaky"] += 1
            return httpx.Response(503) if calls["flaky"] == 1 else httpx.Response(
                200, headers={"content-type": "text/html"}, text="<p>ok</p>")
        return httpx.Response(500)

    fetcher = _http(monkeypatch, handler)
    assert "not HTML" in fetcher.fetch("https://acme.example/file.json").error
    assert fetcher.fetch("https://acme.example/huge").error == "response too large"
    assert fetcher.fetch("https://acme.example/flaky").ok and calls["flaky"] == 2
    assert fetcher.fetch("https://acme.example/down").error == "HTTP 500"
    before = fetcher.requests
    assert fetcher.fetch("https://acme.example/flaky", cancelled=lambda: True).error == "cancelled"
    assert fetcher.requests == before          # a cancelled search sends nothing
    assert decode_html("Rs. 30,000 – 70,000".encode("cp1252"), "utf-8") == "Rs. 30,000 – 70,000"


# ============================================================================ bounded crawl level
def test_crawl_follows_only_career_links_within_depth_and_page_limits():
    home = ('<a href="/blog/hiring-trends">Hiring trends blog</a><a href="/services/web">Web services</a>'
            '<a href="/careers">Careers</a><a href="/about/team">Team</a><a href="/apply-now">Apply now</a>'
            '<a href="https://boards.greenhouse.io/acme">Jobs board</a><a href="/files/jobs.pdf">Openings PDF</a>')
    pages = {
        "https://acme.example/careers": '<a href="/careers/openings">Current Openings</a><a href="/careers/life">Life at Acme careers</a>',
        "https://acme.example/careers/openings": '<a href="/careers/openings/engineering">Engineering jobs</a><h3>Roles</h3>',
        "https://acme.example/careers/openings/engineering": '<a href="/careers/openings/engineering/more">More jobs</a><p>deep</p>',
        "https://acme.example/careers/openings/engineering/more": "<p>too deep</p>",
        "https://acme.example/careers/life": '<a href="/careers/openings">Current Openings</a><p>culture</p>',
    }
    fetcher = FakeFetcher(pages)
    result = crawl(fetcher, [("https://acme.example/", home)], max_depth=3, max_pages=20)
    assert fetcher.urls[0] == "https://acme.example/careers"
    assert fetcher.urls[1] == "https://acme.example/careers/openings"            # strongest link first
    assert "https://acme.example/careers/openings/engineering/more" not in fetcher.urls   # depth 4
    assert not any(part in url for url in fetcher.urls for part in ("blog", "services", "apply", ".pdf", "team"))
    assert len(fetcher.urls) == len(set(fetcher.urls)) == 4
    assert result.external_portals == ["https://boards.greenhouse.io/acme"]
    limited = FakeFetcher(pages)
    assert crawl(limited, [("https://acme.example/", home)], max_pages=2).stop_reason == "page limit reached"
    assert limited.requests == 2
    stopped = FakeFetcher(pages)
    assert crawl(stopped, [("https://acme.example/", home)], cancelled=lambda: True).stop_reason == "cancelled"
    assert stopped.requests == 0
    assert score_link("Current Openings", "https://acme.example/x") > score_link("Careers", "https://acme.example/x") > 0


def test_crawl_skips_duplicate_content():
    home = '<a href="/careers">Careers</a><a href="/jobs">Jobs</a>'
    same = "<h1>Join us</h1><p>No listing here.</p>"
    fetcher = FakeFetcher({"https://acme.example/careers": same, "https://acme.example/jobs": same})
    result = crawl(fetcher, [("https://acme.example/", home)])
    assert len(result.pages) == 1 and result.skipped_duplicates == 1


# ============================================================================ engine: escalation
def test_static_accordion_page_needs_no_browser_and_reports_no_matching_jobs(tmp_path, public, monkeypatch):
    """The reported accordion failure: vacancies exist, none match, and that must be visible."""
    monkeypatch.setattr(CareerAgent, "run", lambda *a, **k: pytest.fail("a complete static page ran the agent"))
    site = _site(tmp_path, {ACC_URL: accordion_page()}, "https://northwind.example/", career=ACC_URL)
    report = _enrich(site, "Web Developer")
    diag = report["diagnostics"]
    assert report["outcome"] == "NO_MATCHING_JOBS" and site.jobs.get_by_company(site.company.id) == []
    assert diag["retrieval_levels"] == ["http_html", "dom"] and ACC_URL not in site.driver.gets   # no browser needed
    assert diag["discovered_titles"] == ACC_TITLES and diag["total_discovered"] == 4
    assert (diag["dom_count"], diag["hidden_dom_count"], diag["saved"]) == (1, 3, 0)
    assert diag["rejections"] == {"profession": 4} and diag["interactive"]["accordions"] == 4
    assert "4 vacancies were found but none matched" in diag["explanation"]
    assert report["ai_calls"] == 0 and report["tokens"] == 0 and site.fetcher.requests == 1
    stored = site.companies.get_by_id(site.company.id)
    assert (stored.discovery_outcome, stored.jobs_discovered, stored.enrichment_status) == \
        ("NO_MATCHING_JOBS", 4, "COMPLETED")
    assert stored.discovery_note().startswith("0 matching of 4 vacancies discovered (NO_MATCHING_JOBS)")
    latest = PortalMemory(site.db).latest_diagnostics("acme")
    assert latest["jobs_discovered"] == 4 and latest["diagnostics"]["discovered_titles"] == ACC_TITLES


def test_accordion_page_saves_every_vacancy_that_matches(tmp_path, public):
    site = _site(tmp_path, {ACC_URL: accordion_page()}, "https://northwind.example/", career=ACC_URL)
    report = _enrich(site, "Java Developer")
    saved = site.jobs.get_by_company(site.company.id)
    assert [job.title for job in saved] == ["JAVA Developer"] and report["outcome"] == "SUCCESS"
    assert saved[0].experience == "4 - 5 Years" and "Hibernate" in (saved[0].requirements or "")
    assert report["diagnostics"]["total_discovered"] == 4 and report["diagnostics"]["rejections"] == {"profession": 3}
    report = _enrich(site, "All")
    assert sorted(job.title for job in site.jobs.get_by_company(site.company.id)) == sorted(ACC_TITLES)
    assert report["outcome"] == "SUCCESS" and report["relevant_jobs"] == 4
    _enrich(site, "All")   # repeat search: same four rows
    assert len(site.jobs.get_by_company(site.company.id)) == 4


def test_tabbed_page_end_to_end_through_the_workflow_to_sqlite_and_mcp(tmp_path, public, monkeypatch):
    """The reported tab failure: vacancies sit in an inactive tab and share one apply link."""
    import mcp_server
    site = _site(tmp_path, {TAB_URL: fixture("tabbed_careers.html")}, "https://bluepeak.example/", career=TAB_URL,
                 name="bluepeak")
    workflow = WorkflowManager(browser_manager=site.browser, companies_repo=site.companies, jobs_repo=site.jobs,
                               contacts_repo=ContactsRepository(site.db))
    workflow.enrichment_manager = site.manager
    progress = []
    session = SearchSession(profession="All", search_mode="smart", enrich_linkedin_website=False)
    workflow.enrich_companies([site.company], session, JobMatcher(profession="All"),
                              on_progress_update=lambda *args: progress.append(args[2]))
    saved = {job.title: job for job in site.jobs.get_by_company(site.company.id)}
    assert sorted(saved) == sorted(TAB_TITLES)
    robotics = saved["Robotics Developer"]
    assert robotics.location == "Jaipur" and "30,000" in robotics.salary and robotics.salary_min == 30000
    assert robotics.job_url == TAB_URL            # no invented per-job URL
    assert saved["Web Designer"].salary is None
    stats = workflow.last_search_stats
    assert stats["outcomes"] == {"SUCCESS": 1} and stats["jobs_discovered"] == 4 and stats["relevant_jobs"] == 4
    assert stats["retrieval_levels"] == {"http_html": 1, "dom": 1} and stats["ai_calls"] == 0
    assert stats["http_requests"] == 1 and stats["pages_visited"] == 1
    monkeypatch.setattr(mcp_server, "get_db", lambda: site.db)
    evidence = {row["field"]: row["value"] for row in mcp_server.get_job_details(robotics.id)["evidence"]}
    assert evidence["tab"] == "Current Openings" and evidence["application_url"] == APPLY_URL
    info = mcp_server.get_company_discovery_diagnostics(site.company.id)
    assert info["discovery_outcome"] == "SUCCESS" and info["vacancies_discovered"] == 4
    assert info["last_run"]["diagnostics"]["relevant_tabs"][0] == "Current Openings"
    runs = mcp_server.get_portal_compatibility()
    assert "diagnostics" not in runs["recent_runs"][0] and runs["by_platform"][0]["vacancies_discovered"] == 4


def test_profession_filter_keeps_only_matching_vacancies_and_explains_the_rest(tmp_path, public):
    site = _site(tmp_path, {TAB_URL: fixture("tabbed_careers.html")}, "https://bluepeak.example/", career=TAB_URL)
    report = _enrich(site, "PHP Developer")
    assert [job.title for job in site.jobs.get_by_company(site.company.id)] == ["PHP Developer"]
    rejected = {item["title"]: item["stage"] for item in report["diagnostics"]["rejected"]}
    assert rejected == {"Dotnet Developer": "validation", "Robotics Developer": "profession",
                        "Web Designer": "profession", "HR Executive": "profession"}
    assert report["jobs_discovered"] == 4 and report["relevant_jobs"] == 1


def test_eligibility_rejections_are_recorded_by_stage(tmp_path, public):
    site = _site(tmp_path, {TAB_URL: fixture("tabbed_careers.html")}, "https://bluepeak.example/", career=TAB_URL)
    intent = SearchIntent(professions=["All"], locations=["Gurgaon"])
    report = _enrich(site, "All", intent=intent)
    assert [job.title for job in site.jobs.get_by_company(site.company.id)] == ["Web Designer"]
    assert report["diagnostics"]["rejections"].get("location") == 3 and report["filtered_out"] == 3


def test_navigation_memory_is_the_first_level(tmp_path, public):
    site = _site(tmp_path, {ACC_URL: accordion_page()}, "https://northwind.example/", career=None)
    site.manager.careers_scraper.discover_career_url = lambda **kwargs: pytest.fail("memory hit must skip discovery")
    PortalMemory(site.db).success("acme", ACC_URL)
    report = _enrich(site, "Java Developer")
    assert report["diagnostics"]["retrieval_levels"][0] == "navigation_memory"
    assert report["relevant_jobs"] == 1 and site.fetcher.urls == [ACC_URL]


def test_complete_ats_feed_stops_before_any_page_is_fetched(tmp_path, public, monkeypatch):
    site = _site(tmp_path, {}, "https://acme.example/", career="https://boards.greenhouse.io/acme")
    feed = [Job(title="Java Developer", job_url="https://boards.greenhouse.io/acme/jobs/1", source="ats_greenhouse"),
            Job(title="Recruiter", job_url="https://boards.greenhouse.io/acme/jobs/2", source="ats_greenhouse")]
    monkeypatch.setattr(ats_feeds, "fetch_feed_jobs", lambda *a, **k: feed)
    report = _enrich(site, "Java Developer")
    diag = report["diagnostics"]
    assert diag["retrieval_levels"] == ["ats_feed"] and site.fetcher.requests == 0
    assert site.driver.gets == ["https://acme.example/"]            # only the homepage check, no portal page
    assert (diag["feed_count"], diag["total_discovered"], report["relevant_jobs"]) == (2, 2, 1)


def test_crawl_level_finds_vacancies_one_link_below_the_career_page(tmp_path, public, monkeypatch):
    monkeypatch.setattr(CareerAgent, "run", lambda *a, **k: pytest.fail("crawl result was complete"))
    pages = {
        "https://acme.example/careers": ('<h1>Careers at Acme</h1><p>Grow with us.</p>'
                                         '<a href="/careers/current-openings">View Current Openings</a>'
                                         '<a href="/blog">Blog</a>'),
        "https://acme.example/careers/current-openings": (
            '<h2>Current openings</h2><h3>Java Developer</h3><p>Experience: 2-4 years. Skills required: Spring Boot.</p>'
            '<h3>Sales Executive</h3><p>Experience: 0-2 years. Requirements: communication skills.</p>'),
    }
    site = _site(tmp_path, pages, "https://acme.example/", career="https://acme.example/careers")
    report = _enrich(site, "Java Developer")
    diag = report["diagnostics"]
    assert [job.title for job in site.jobs.get_by_company(site.company.id)] == ["Java Developer"]
    assert "link_crawl" in diag["retrieval_levels"] and "browser_agent" not in diag["retrieval_levels"]
    assert diag["pages_crawled"] == 1 and diag["total_discovered"] == 2
    assert "https://acme.example/blog" not in site.fetcher.urls


@pytest.mark.parametrize("source,used", [("homepage_link", False), ("duckduckgo_search", True)])
def test_web_search_level_is_recorded_only_when_it_located_the_portal(tmp_path, public, source, used):
    site = _site(tmp_path, {ACC_URL: accordion_page()}, "https://northwind.example/", career=ACC_URL, source=source)
    report = _enrich(site, "Java Developer")
    assert ("web_search" in report["diagnostics"]["retrieval_levels"]) is used


def test_stated_no_openings_is_no_vacancies_but_an_unreadable_page_is_not(tmp_path, public):
    empty = "<h1>Careers</h1><p>There are no current openings at the moment. Please check back later.</p>"
    site = _site(tmp_path, {"https://acme.example/careers": empty}, "https://acme.example/",
                 career="https://acme.example/careers")
    report = _enrich(site, "Java Developer")
    assert report["outcome"] == "NO_VACANCIES" and "browser_agent" not in report["diagnostics"]["retrieval_levels"]
    assert "no current openings" in report["diagnostics"]["explanation"]

    blank = "<h1>Careers</h1><div id='app'></div>"
    other = _site(tmp_path, {"https://acme.example/careers": blank}, "https://acme.example/",
                  career="https://acme.example/careers", name="blank")
    report = _enrich(other, "Java Developer")
    assert report["outcome"] in ("PORTAL_UNSUPPORTED", "EXTRACTION_FAILED")      # never "no vacancies"
    stored = other.companies.get_by_id(other.company.id)
    assert stored.discovery_outcome == report["outcome"] and "No vacancies could be extracted" in \
        report["diagnostics"]["explanation"]

    missing = _site(tmp_path, {}, "https://acme.example/", career=None, name="missing")
    report = _enrich(missing, "Java Developer")
    assert report["outcome"] == "PORTAL_NOT_FOUND" and not report["portal_found"]
    assert "No career page was found" in report["diagnostics"]["explanation"]


def test_javascript_rendered_page_escalates_to_the_browser(tmp_path, public):
    shell = "<html><body><div id='root'></div><script src='/app.js'></script></body></html>"
    site = _site(tmp_path, {ACC_URL: accordion_page()}, "https://northwind.example/", career=ACC_URL,
                 http={ACC_URL: shell})
    report = _enrich(site, "Java Developer")
    levels = report["diagnostics"]["retrieval_levels"]
    assert levels[:3] == ["http_html", "dom", "browser_render"] and "browser_agent" not in levels
    assert [job.title for job in site.jobs.get_by_company(site.company.id)] == ["JAVA Developer"]


def test_cancellation_stops_before_any_request(tmp_path, public):
    site = _site(tmp_path, {ACC_URL: accordion_page()}, "https://northwind.example/", career=ACC_URL)
    engine = site.manager.retrieval_engine
    result = engine.discover_jobs(site.company, JobMatcher(profession="All"), cancellation_token=lambda: True,
                                  browser_stage=lambda *a: pytest.fail("cancelled search opened a browser"))
    assert result.outcome == "CANCELLED" and site.fetcher.requests == 0 and result.jobs == []


def test_fast_mode_reads_static_sections_without_agent_or_model(tmp_path, public, monkeypatch):
    monkeypatch.setattr(CareerAgent, "run", lambda *a, **k: pytest.fail("fast mode ran the agent"))
    site = _site(tmp_path, {TAB_URL: fixture("tabbed_careers.html")}, "https://bluepeak.example/", career=TAB_URL)
    report = _enrich(site, "PHP Developer", search_mode="fast")
    assert report["outcome"] == "SUCCESS" and report["relevant_jobs"] == 1 and report["ai_calls"] == 0


def test_smartrecruiters_feed_is_read_past_the_first_hundred_postings():
    requested = []

    def handler(request):
        offset = int(request.url.params.get("offset", 0))
        requested.append(offset)
        content = [{"id": str(number), "name": f"Engineer {number}"} for number in range(offset, min(offset + 100, 250))]
        return httpx.Response(200, json={"offset": offset, "limit": 100, "totalFound": 250, "content": content})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    jobs = ats_feeds.fetch_feed_jobs("smartrecruiters", "acme", client=client)
    assert len(jobs) == 250 and len({job.job_url for job in jobs}) == 250 and requested == [0, 100, 200]

    def endless(request):   # a board that never reports a total is still bounded
        offset = int(request.url.params.get("offset", 0))
        return httpx.Response(200, json={"content": [{"id": f"{offset}-{n}", "name": "Role"} for n in range(100)]})

    jobs = ats_feeds.fetch_feed_jobs("smartrecruiters", "acme", client=httpx.Client(transport=httpx.MockTransport(endless)))
    assert len(jobs) == ats_feeds.SMARTRECRUITERS_MAX_PAGES * 100


# ============================================================================ browser: navigate vs. interact
def test_click_classification_and_page_identity():
    page = "https://acme.example/careers.html"
    assert classify_click("tab", f"{page}#pills-profile", page) == ("interact", "")
    assert classify_click(None, f"{page}#openings", page) == ("interact", "")          # resolved same-page anchor
    assert classify_click(None, "javascript:void(0)", page) == ("interact", "")
    assert classify_click(None, "", page) == ("interact", "")                           # button without href
    assert classify_click(None, "https://acme.example/jobs", page) == ("navigate", "https://acme.example/jobs")
    assert classify_click(None, "https://jobs.other.example/acme#list", page)[0] == "navigate"
    assert page_key(f"{page}#pills-profile") == page                                    # in-page anchor
    assert page_key("https://acme.example/#/jobs") == "https://acme.example/#/jobs"     # hash route is a page
    assert control_kind("a", {"data-toggle": "pill"}) == control_kind("button", {"role": "tab"}) == "tab"
    assert control_kind("div", {"data-bs-toggle": "collapse"}) == control_kind("summary", {}) == "accordion"
    assert control_kind("button", {"aria-expanded": "false", "aria-haspopup": "menu"}) is None   # nav dropdown
    assert control_kind("a", {"data-toggle": "dropdown", "aria-expanded": "false"}) is None


def test_loading_a_tab_link_does_nothing_but_clicking_it_activates_the_tab(public):
    """Root cause of the tab failure: the tab's href was loaded with driver.get() instead of clicked."""
    browser = LiveBrowser({TAB_URL: fixture("tabbed_careers.html")})
    tools = BrowserTools(browser)
    tools.navigate(TAB_URL)
    driver = browser.driver
    tab = next(e for e in driver.find_elements(By.CSS_SELECTOR, "[role='tab']") if e.text == "Current Openings")
    assert tab.get_attribute("href") == f"{TAB_URL}#pills-profile"      # resolved, as Selenium reports it
    header = driver.find_elements(By.CSS_SELECTOR, ".job-card-header")[0]
    driver.get(tab.get_attribute("href"))                                # what the old code did
    assert not header.is_displayed() and tab.get_attribute("aria-selected") == "false"

    driver.get(TAB_URL)
    observation = tools.observe()
    item = next(e for e in observation["elements"] if e["text"] == "Current Openings")
    assert item["kind"] == "tab" and item["active"] is False and item["target"] == "#pills-profile" and item["href"] == ""
    assert observation["state"]["active_tabs"] == ["Our Culture"]
    gets = list(driver.gets)
    outcome = tools.act(BrowserAction(action="activate_tab", element_id=item["element_id"]), None)
    assert outcome == {"interactive": True, "kind": "tab", "changed": True}
    assert driver.gets == gets and driver.current_url == TAB_URL         # clicked, not loaded; URL unchanged
    after = tools.observe()
    assert after["state"]["active_tabs"] == ["Current Openings"]
    assert sum(1 for e in after["elements"] if e.get("kind") == "accordion") == 4


def test_accordion_controls_survive_a_large_menu_and_personal_inputs_are_hidden(public):
    browser = LiveBrowser({ACC_URL: accordion_page()})
    tools = BrowserTools(browser)
    tools.navigate(ACC_URL)
    observation = tools.observe()
    accordions = [e for e in observation["elements"] if e.get("kind") == "accordion"]
    assert [e["text"] for e in accordions] == ACC_TITLES and len(observation["elements"]) == 65
    assert [e["expanded"] for e in accordions] == [True, False, False, False]
    assert accordions[1]["target"] == "#collapseFour" and observation["interactive"]["accordions"] == 4
    texts = " ".join(e["text"] for e in observation["elements"])
    assert "Email" not in texts and "mobile" not in texts and "chooseFile" not in texts
    java = accordions[1]
    assert tools.act(BrowserAction(action="expand", element_id=java["element_id"]), None)["changed"] is True
    assert "#collapseFour" in tools.observe()["state"]["expanded"]
    assert browser.driver.gets == [ACC_URL]


def test_application_chat_and_enquiry_controls_are_never_operated(public):
    browser = LiveBrowser({ACC_URL: accordion_page(0)})
    tools = BrowserTools(browser)
    tools.navigate(ACC_URL)
    observation = tools.observe()
    by_text = {e["text"]: e for e in observation["elements"]}
    for label in ("SUBMIT DETAILS", "Send Enquiry", "Chat with us"):
        with pytest.raises(ValueError):
            tools.act(BrowserAction(action="click", element_id=by_text[label]["element_id"]), None)
    name_field = next(e for e in observation["elements"] if e["type"] == "input" and "Your Name" in e["text"])
    with pytest.raises(ValueError):
        tools.act(BrowserAction(action="type", element_id=name_field["element_id"], text="Jane Candidate"),
                  "Java Developer")
    driver = browser.driver
    assert driver.submitted == [] and driver.typed == [] and driver.handlers == [] and driver.gets == [ACC_URL]


def test_expandable_header_with_a_nested_apply_link_is_expanded_not_followed(public):
    browser = LiveBrowser({TAB_URL: fixture("tabbed_careers.html")})
    tools = BrowserTools(browser)
    tools.navigate(TAB_URL)
    tab = next(e for e in tools.observe()["elements"] if e["text"] == "Current Openings")
    tools.act(BrowserAction(action="activate_tab", element_id=tab["element_id"]), None)
    observation = tools.observe()
    header = next(e for e in observation["elements"] if e.get("kind") == "accordion" and "PHP Developer" in e["text"])
    assert tools.act(BrowserAction(action="expand", element_id=header["element_id"]), None)["changed"] is True
    assert "#php-dev" in tools.observe()["state"]["expanded"]
    apply_links = [e for e in tools.observe()["elements"] if e["text"] in ("Apply", "Apply Now")]
    assert apply_links                                    # visible, external, and never chosen by the agent
    assert all(APPLY_URL not in url for url in browser.driver.gets) and browser.driver.current_url == TAB_URL


def test_in_page_control_that_opens_a_window_is_closed_and_reported(public):
    page = ('<h2>Open roles</h2><div data-toggle="collapse" data-target="#x" aria-expanded="false">QA Engineer</div>'
            '<div id="x" class="collapse"></div>')
    closed = []
    browser = LiveBrowser({"https://acme.example/careers": page}, popups=["QA Engineer"])
    driver = browser.driver
    driver.switch_to = SimpleNamespace(window=lambda handle: None, default_content=lambda: None,
                                       frame=lambda frame: None)
    driver.close = lambda: (closed.append(1), driver.window_handles.pop())
    tools = BrowserTools(browser)
    tools.navigate("https://acme.example/careers")
    item = next(e for e in tools.observe()["elements"] if e.get("kind") == "accordion")
    with pytest.raises(ValueError, match="new window"):
        tools.act(BrowserAction(action="expand", element_id=item["element_id"]), None)
    assert closed == [1] and driver.window_handles == ["main"]


# ============================================================================ agent: same-URL state
def test_agent_activates_a_tab_whose_content_loads_on_click(public):
    html, lazy = make_lazy(fixture("tabbed_careers.html"), ["pills-profile"])
    result, driver = _agent({TAB_URL: html}, TAB_URL, lazy=lazy)
    assert sorted(job.title for job in result["jobs"]) == sorted(TAB_TITLES)
    metrics = result["metrics"]
    assert metrics["tabs_activated"] == 1 and metrics["ai_calls"] == 0 and metrics["browser_action_failures"] == 0
    assert driver.gets == [TAB_URL] and set(result["visited_urls"]) == {TAB_URL}     # one URL, several states
    assert result["outcome"] == SearchOutcome.SUCCESS and "repeated" not in result["stop_reason"]
    assert "Current Openings" in driver.clicks and "Hiring Process" not in driver.clicks
    assert {"action": "click", "label": "Current Openings", "kind": "tab"} in result["path_hints"]


def test_agent_expands_each_collapsed_vacancy_whose_details_load_on_click(public):
    html, lazy = make_lazy(fixture("tabbed_careers.html"), ["pills-profile"])
    pane_html, panels = make_lazy(f'<div id="wrap">{lazy["pills-profile"]}</div>', TAB_PANELS)
    lazy = {"pills-profile": pane_html, **panels}
    result, driver = _agent({TAB_URL: html}, TAB_URL, lazy=lazy)
    jobs = {job.title: job for job in result["jobs"]}
    assert sorted(jobs) == sorted(TAB_TITLES) and len(result["jobs"]) == 4   # details refresh, never duplicate
    assert result["metrics"]["tabs_activated"] == 1 and result["metrics"]["accordions_expanded"] == 4
    assert jobs["Robotics Developer"].location == "Jaipur" and "Laravel" in (jobs["PHP Developer"].requirements or "")
    assert driver.gets == [TAB_URL] and not any("Apply" in click for click in driver.clicks)
    assert result["metrics"]["interactions"] == 5 and result["outcome"] == SearchOutcome.SUCCESS


def test_agent_follows_fragment_updating_tabs_as_one_page(public):
    html, lazy = make_lazy(fixture("tabbed_careers.html"), ["pills-profile"])
    result, driver = _agent({TAB_URL: html}, TAB_URL, lazy=lazy, hash_tabs=True)
    assert driver.current_url == f"{TAB_URL}#pills-profile" and driver.gets == [TAB_URL]
    assert sorted(job.title for job in result["jobs"]) == sorted(TAB_TITLES)
    assert {job.job_url for job in result["jobs"]} == {TAB_URL}          # the fragment is not job identity
    assert result["first_job_page_url"] == TAB_URL


def test_agent_reads_static_accordion_page_without_touching_forms(public):
    result, driver = _agent({ACC_URL: accordion_page()}, ACC_URL, profession="Web Developer")
    assert result["jobs"] == [] and result["discovery"]["discovered"] == ACC_TITLES
    assert result["outcome"] == SearchOutcome.NO_MATCHING_JOBS
    assert driver.submitted == [] and driver.typed == []
    assert not any(click in ("For Internship", "For Job", "SUBMIT DETAILS", "Chat with us") for click in driver.clicks)


def test_noop_interaction_is_a_failed_action_not_a_loop(public):
    page = ('<h1>Careers</h1><ul role="tablist">'
            '<li><a class="active" data-toggle="tab" href="#about" aria-selected="true">About</a></li>'
            '<li><a data-toggle="tab" href="#jobs">Job Openings</a></li>'
            '<li><a data-toggle="tab" href="#positions">Open Positions</a></li></ul>'
            '<div class="tab-content"><div id="about" class="tab-pane active"><p>We build things.</p></div>'
            '<div id="jobs" class="tab-pane"></div><div id="positions" class="tab-pane"></div></div>')
    lazy = {"positions": '<h3>Support Engineer</h3><p>Experience: 1-3 years. Requirements: Linux and networking '
                         'skills. Location: Jaipur</p>'}
    url = "https://acme.example/careers"
    result, driver = _agent({url: page}, url, lazy=lazy, dead=["Job Openings"])
    assert [job.title for job in result["jobs"]] == ["Support Engineer"]
    assert driver.clicks.count("Job Openings") == 1                      # the dead control is not retried
    metrics = result["metrics"]
    assert metrics["browser_action_failures"] == 1 and metrics["tabs_activated"] == 1
    assert "repeated" not in result["stop_reason"]


def test_section_exploration_is_bounded(public, monkeypatch):
    monkeypatch.setattr(settings.get_config(), "ai_max_section_interactions", 3)
    cards = "".join(f'<div class="card"><button data-toggle="collapse" data-target="#c{n}" aria-expanded="false">'
                    f'Engineer Level {n}</button><div id="c{n}" class="collapse"></div></div>' for n in range(8))
    lazy = {f"c{n}": f"<p>Experience: {n}+ years. Requirements: Python skills. Location: Pune</p>" for n in range(8)}
    url = "https://acme.example/careers"
    result, driver = _agent({url: f"<h2>Current openings</h2>{cards}"}, url, lazy=lazy)
    assert result["metrics"]["interactions"] == 3 and len(driver.clicks) == 3
    assert result["metrics"]["accordions_expanded"] == 3


class TabModel:
    """Mock LLM that understands an unusual tab label and answers with activate_tab."""

    def __init__(self, wrong_first=False):
        self.calls, self.pages, self.wrong_first = 0, [], wrong_first

    def bind_tools(self, tools, tool_choice=None):
        self.schema = tools[0]
        return self

    def invoke(self, prompt):
        self.calls += 1
        usage = {"input_tokens": 400, "output_tokens": 20, "total_tokens": 420}
        if self.schema is not BrowserAction:
            return SimpleNamespace(tool_calls=[{"args": {"jobs": []}}], usage_metadata=usage)
        page = json.loads(prompt[prompt.index('{"page":'):])["page"]
        self.pages.append(page)
        if self.wrong_first and self.calls == 1:
            link = next(item for item in page["elements"] if item["text"] == "Team stories")
            return SimpleNamespace(tool_calls=[{"args": {"action": "activate_tab", "element_id": link["element_id"]}}],
                                   usage_metadata=usage)
        for item in page["elements"]:
            if item.get("kind") == "tab" and item["text"] == "Come aboard" and not item.get("active"):
                return SimpleNamespace(tool_calls=[{"args": {"action": "activate_tab",
                                                             "element_id": item["element_id"]}}], usage_metadata=usage)
        return SimpleNamespace(tool_calls=[{"args": {"action": "stop"}}], usage_metadata=usage)


MODEL_PAGE = ('<h1>Acme people</h1><a href="/stories">Team stories</a>'
              '<ul role="tablist"><li><a class="active" data-toggle="tab" href="#values" aria-selected="true">Values</a></li>'
              '<li><a data-toggle="tab" href="#aboard">Come aboard</a></li></ul>'
              '<div class="tab-content"><div id="values" class="tab-pane active"><p>Kindness first.</p>'
              '<input type="email" name="newsletter" placeholder="Your email"></div>'
              '<div id="aboard" class="tab-pane"></div></div>')
MODEL_LAZY = {"aboard": '<h2>Current openings</h2><h3>Backend Developer</h3><p>Experience: 2-5 years. Requirements: Python and Django '
                        'skills. Location: Jaipur</p>'}


def test_model_can_choose_activate_tab_and_gets_a_compact_observation(public):
    model = TabModel()
    url = "https://acme.example/people"
    result, driver = _agent({url: MODEL_PAGE}, url, model=model, lazy=MODEL_LAZY)
    assert [job.title for job in result["jobs"]] == ["Backend Developer"]
    assert model.calls == 1 and result["metrics"]["model_actions"] == 1 and result["metrics"]["tabs_activated"] == 1
    page = model.pages[0]
    assert page["active_tab"] == "Values" and len(page["elements"]) <= 40 and len(page["summary"]) <= 3200
    tab = next(item for item in page["elements"] if item["text"] == "Come aboard")
    assert tab["kind"] == "tab" and tab["target"] == "#aboard" and "href" not in tab
    assert next(item for item in page["elements"] if item["text"] == "Team stories")["href"] == "/stories"
    assert "email" not in json.dumps(page).lower()                       # no personal-data fields for the model
    assert driver.gets == [url]


def test_model_tab_decision_on_a_non_tab_is_rejected_and_corrected(public):
    model = TabModel(wrong_first=True)
    url = "https://acme.example/people"
    result, driver = _agent({url: MODEL_PAGE}, url, model=model, lazy=MODEL_LAZY)
    assert model.calls == 2 and driver.gets == [url]                     # the link was never opened as a "tab"
    assert [job.title for job in result["jobs"]] == ["Backend Developer"]


def test_dynamic_tab_page_end_to_end_reaches_the_agent_and_saves_jobs(tmp_path, public):
    html, lazy = make_lazy(fixture("tabbed_careers.html"), ["pills-profile"])
    site = _site(tmp_path, {TAB_URL: html}, "https://bluepeak.example/", career=TAB_URL, lazy=lazy)
    report = _enrich(site, "PHP Developer")
    diag = report["diagnostics"]
    assert [job.title for job in site.jobs.get_by_company(site.company.id)] == ["PHP Developer"]
    assert diag["retrieval_levels"][-1] == "browser_agent" and diag["tabs_activated"] == 1
    assert diag["total_discovered"] == 4 and report["ai_calls"] == 0 and report["outcome"] == "SUCCESS"
    assert diag["rejections"]["profession"] == 3
    nav = PortalMemory(site.db).get_navigation("acme")
    assert {"action": "click", "label": "Current Openings"} in nav["hints"]
    # second search: the learned tab is reused and nothing is duplicated
    report = _enrich(site, "PHP Developer")
    assert report["learned_path_used"] and len(site.jobs.get_by_company(site.company.id)) == 1


def test_workflow_summary_separates_discovered_from_matching(tmp_path, public):
    site = _site(tmp_path, {ACC_URL: accordion_page()}, "https://northwind.example/", career=ACC_URL)
    workflow = WorkflowManager(browser_manager=site.browser, companies_repo=site.companies, jobs_repo=site.jobs,
                               contacts_repo=ContactsRepository(site.db))
    workflow.enrichment_manager = site.manager
    progress = []
    session = SearchSession(profession="Web Developer", search_mode="smart", enrich_linkedin_website=False)
    workflow.enrich_companies([site.company], session, JobMatcher(profession="Web Developer"),
                              on_progress_update=lambda *args: progress.append(args[2]))
    stats = workflow.last_search_stats
    assert stats["outcomes"] == {"NO_MATCHING_JOBS": 1} and stats["no_matching_jobs"] == 1
    assert (stats["jobs_discovered"], stats["relevant_jobs"], stats["failed_portals"]) == (4, 0, 0)
    assert stats["rejections"] == {"profession": 4}
    assert any("4 vacancies discovered" in message and "no matching vacancy" in message for message in progress)
