# Agentic job discovery progress

Last updated 2026-12-12 (multi-level retrieval engine session). Nothing is committed.

## Completed Tasks

This session:

- Multi-level retrieval engine `core/retrieval/retrieval_engine.py` (`IntelligentWebRetrievalEngine.discover_jobs`): memory → ATS feed → HTTP HTML → complete DOM → bounded crawl → browser render → LangGraph agent. Stops escalating when extraction is complete; keeps partial results.
- Complete DOM parser `core/retrieval/dom_parser.py`: Bootstrap 4/5 tabs and pills, ARIA tabs, collapse/accordion, `<details>`, modal triggers with static content, title-first blocks, heading runs, tables. Excludes nav, header, footer, forms, templates, testimonials, service/marketing blocks.
- HTTP level `core/retrieval/http_fetcher.py`: pooled client, every redirect hop validated, HTML only, 3 MB cap, bounded retries, per-domain pacing, cancellation.
- Crawl level `core/retrieval/link_crawler.py`: scored same-site career links, depth and page limits, URL and content dedupe, external ATS portal detection.
- Browser agent `core/ai/career_agent.py`: navigate vs. interact classification, `activate_tab` / `expand` actions, real click with settle-and-verify, browser-state fingerprint (URL + fragment + active tab + expanded sections), no-op interaction handling, deterministic section exploration, compact model observation, one-round-trip page snapshot.
- Job identity: `Job.url_shared`, `Job.dedupe_key()`, `merge_job()`; fingerprint and DB upsert no longer merge different vacancies that share a page or apply URL.
- Outcomes and diagnostics: `NO_MATCHING_JOBS`, `PORTAL_NOT_FOUND`; per-company diagnostics (levels, counts per method, tabs/accordions, rejections per stage, explanation) stored in `portal_compatibility.diagnostics`, `companies.discovery_outcome`, `companies.jobs_discovered`.
- Surfaces: workflow summary, results table badge ("matching / discovered" + tooltip), enrichment overview row, MCP tool `get_company_discovery_diagnostics`.
- SmartRecruiters feed reads past the first 100 postings (offset paging, 20-page cap).
- `.env.example` lists the new settings.

Earlier sessions (unchanged): LLM runtime, search intent, job filters, portal memory, ATS feeds, MCP search service, parallel company search, UI search mode.

## Verified Root Causes

Evidence: the user's database (search 28), `logs/app.log`, the two saved live pages, offline reproduction with the old code.

1. Vacancies inside accordions and inactive tabs were never parsed. The old scraper only looked at elements with job-like class names and links. Synarion: 0 jobs for any developer profession, one bogus "We're Hiring!" job for "All". True Value: 2 jobs for "Web Developer", 34 for "All" including "Apply", "Job Summary", "Requirements".
2. Tab links were loaded with `driver.get()` instead of clicked. Selenium returns `href="#pane"` as `<page>#pane`, so the `startswith("#")` check never matched; the heuristic then treated the tab as "already visited". Confirmed in real Chrome: loading the href leaves the pane hidden.
3. The agent's 65-element cap cut off the accordion buttons on the menu-heavy page (positions 178–181 of 257).
4. Jobs sharing one URL were merged in four places (two in-memory maps, the fingerprint, the DB lookup). True Value enrichment crashed twice with `UNIQUE constraint failed: jobs.company_id, jobs.title, jobs.job_url`.
5. Zero matching jobs and zero vacancies looked the same ("COMPLETED, Jobs 0"). For "Web Developer" none of Synarion's four vacancies match (relevance 0–18, threshold 50); that is a correct filter result that was not explained.
6. The AI budget was spent before these companies (19,307 of 20,000 tokens in search 28; one Synarion decision cost 4,627 tokens). Both pages are now read without any model call.
7. Expired JSON-LD (True Value, `validThrough` 2023-03-31) produced stale titles.
8. Found by the real-Chrome test this session: a `<button>` without a `type` attribute reports `type="submit"`, so accordion buttons were blocked as form submissions; a vacancy seen first by header and later with details was stored twice.

## Files Modified

New: `core/retrieval/{__init__,dom_parser,http_fetcher,link_crawler,retrieval_engine}.py`, `tests/test_retrieval_engine.py`, `tests/retrieval_fakes.py`, `tests/fixtures/accordion_careers.html`, `tests/fixtures/tabbed_careers.html`.

Changed: `core/ai/career_agent.py`, `core/ai/portal_memory.py`, `core/enrichment_manager.py`, `core/workflow_manager.py`, `scrapers/careers.py`, `scrapers/ats_feeds.py`, `database/models.py`, `database/database.py`, `database/repositories.py`, `notifications/identity.py`, `config/settings.py`, `mcp_server.py`, `ui/results_widget.py`, `ui/enrichment_widget.py`, `.env.example`, `tests/conftest.py`, `tests/test_career_browser_integration.py`, `tests/test_agentic_discovery.py` (one assertion: `EXTRACTION_FAILED` → `PORTAL_NOT_FOUND`).

## Regression Tests

- Full suite: 200 passed, 8 skipped (opt-in), about 47 s. Before this session: 148 passed, 7 skipped.
- `tests/test_retrieval_engine.py`: 46 tests (52 cases). DOM structures, exclusions, pending sections, completeness, job identity, DB upsert and migration, HTTP limits, crawl limits, every engine level, outcomes, diagnostics, navigate vs. click, unsafe controls, same-URL state, no-op interactions, interaction budget, model `activate_tab`, end to end to SQLite and MCP.
- Opt-in real Chrome (`RUN_BROWSER_INTEGRATION=1`), local fixtures with click-loaded content: tab page 4 jobs, 1 tab + 4 accordions, 0 AI calls, 6.6 s; accordion page with 90 menu links 4 jobs, 3 expansions, 4.4 s, no POST. Before the page snapshot the same runs took 21.4 s and 34.3 s.
- Live, read-only, one GET per portal, temp DB, no model, no browser (2026-12-12):

| Portal | Search | Discovered | Saved | Outcome | Levels | AI calls |
|---|---|---|---|---|---|---|
| synarionit.com/career.html | Web Developer | 4 | 0 | NO_MATCHING_JOBS | memory, HTTP, DOM | 0 |
| synarionit.com/career.html | All | 4 | 4 | SUCCESS | memory, HTTP, DOM | 0 |
| truevalueinfosoft.com/careers.html | Web Developer | 16 | 1 | SUCCESS | memory, HTTP, DOM | 0 |
| truevalueinfosoft.com/careers.html | All | 16 | 16 | SUCCESS | memory, HTTP, DOM | 0 |

- Measured on the saved pages: DOM parse 0.19 s (167 KB) and 0.72 s (203 KB); model observation about 1,780 and 1,610 tokens (chars/4) against 2,940 and 2,710 uncompacted.

## Current Architecture

```
Google Maps discovery (unchanged) → Company
  → WorkflowManager.enrich_companies (parallel workers, shared budget)
    → EnrichmentManager._enrich_career_jobs
      → IntelligentWebRetrievalEngine.discover_jobs
          1 PortalMemory  2 ats_feeds  3 HttpFetcher  4 CareersScraper + dom_parser
          5 link_crawler  6 existing web lookup  7 browser render  8 CareerAgent (LangGraph)
      → _postprocess_jobs (validate, eligibility, dedupe, rejection reasons)
      → JobsRepository.upsert (shared-URL aware) → evidence, diagnostics, outcome
  → summary → UI badge/tooltip, MCP tools, notifications (unchanged)
```

## Remaining Requirements

- Crawl is sequential; all targets are on one domain and per-domain pacing applies. No 5-way concurrency.
- Level 6 reuses the existing search lookup; no new web-search module.
- Embedded page JSON other than JSON-LD is not parsed.
- Modals: static content only. Content loaded into a modal by script is not explored.
- Workday, iCIMS, Taleo, SuccessFactors, Oracle, Zoho: detected only.
- The agent's click path is verified in real Chrome on local fixtures only; the two public portals needed no browser.
- UI changes are covered by widget tests, not by a manual run of the desktop app.
- Parallel workers are not benchmarked on real sites.
- The user's existing database still holds the five merged True Value rows from before the fix; a new search updates or adds rows, it does not delete old ones.

## Known Blockers

- Paid-model behaviour is unverified; only the configured free model was used (earlier session).
- DNS rebinding is only partly mitigated (see earlier notes).
- Wider public-site testing needs permission per site.

## Next Implementation Step

Run one normal search from the desktop app for "Web Developer" in Jaipur and confirm the badge and tooltip for both companies. Then decide whether to clean the five old merged True Value rows.

## Resume context

Search chain: `MainWindow` → `SearchWorkflowWorker` → `WorkflowManager` → `EnrichmentManager` → `IntelligentWebRetrievalEngine` → (`CareersScraper`/`dom_parser` → `CareerAgent`). Opt-in tests: `RUN_BROWSER_INTEGRATION=1`, `RUN_OPENROUTER_LIVE=1`, `RUN_PUBLIC_PORTAL_LIVE=1`. Preserve dirty worktree changes.
