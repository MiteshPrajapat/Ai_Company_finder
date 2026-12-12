# Agentic job discovery implementation plan

Scope: extend the active root application; preserve the existing search, UI, MCP, and notification paths. The nested `AI_job_finder/` copy is historical and excluded.

Status as of 2026-12-12 (expanded master prompt). Status words: VERIFIED = automated test plus, where stated, a live run; NOT LIVE-TESTED = tests only use controlled fixtures; PARTIAL = some sub-requirements missing.

## Phase 1 — Recover current state — VERIFIED

Baseline before this session: 88 passed, 2 skipped. The code was ahead of the notes (persistent cache, search budget and path tables already existed). Dirty user changes preserved.

## Phase 2 — Critical reliability — VERIFIED (free model only)

- Shared runtime `core/ai/llm_runtime.py`: error classification, retry with backoff/jitter/Retry-After, cancellable waits, native tool calls with JSON fallback, budget reserve/settle on success and failure, global model-call semaphore.
- Root cause of the earlier "request did not return": `langchain-openrouter` 0.3.0 passes the timeout in seconds as SDK milliseconds and leaves the SDK's 1-hour connection-retry policy on. Fixed in `configured_model()` (timeout in ms, SDK retries off, `ai_request_timeout`).
- Search-wide token, call and time budgets (SQLite `BEGIN IMMEDIATE`, or in-memory with a lock).
- Live: configured free model returns a validated `BrowserAction` through the production path.

## Phase 3 — Autonomous navigation — VERIFIED on controlled sites; NOT LIVE-TESTED on public custom portals

- Deterministic-first heuristics, learned hints, nested iframes (depth ≤ 2, ≤ 8 frames), selects with location aliases, autocomplete, pagination, detail pages, crash recovery, structure fingerprints, CDP network/download guards, per-domain rate limiting, outcome classification.
- Real model plus real Chrome on the controlled two-server fixture: 2 of 2 jobs found.
- Empty model-chosen extracts return to navigation; NO_VACANCIES requires the page to say so.

## Phase 4 — Intelligent search — VERIFIED (rules + mock LLM); LLM path NOT LIVE-TESTED

Structured `SearchIntent` (rules, plus grounded LLM merge), alternative queries, salary/stipend/experience/work-mode/location/posted-date filters with an include/exclude policy for unknown values.

## Phase 5 — Performance — PARTIAL

Persistent AI cache (versioned keys, TTL, size cap), learned navigation paths with expiry/confidence, official ATS feeds (Greenhouse, Lever, Ashby, SmartRecruiters), bounded parallel company search (default 1 worker). No benchmark on real company portals.

## Phase 6 — Application integration — VERIFIED (tests); UI NOT MANUALLY TESTED

Search-mode selector (Fast/Smart/Deep AI), metrics through progress messages and `search_statistics`, MCP tools, shared repository database, log redaction. No dedicated metrics widget.

## Phase 7 — Verification — VERIFIED

Full suite 200 passed, 8 skipped (opt-in live tests). Opt-in live runs recorded in `IMPLEMENTATION_PROGRESS.md`.

## Phase 8 — Final audit — DONE, NOT PRODUCTION-READY

See "Remaining requirements" and "Known blockers" in `IMPLEMENTATION_PROGRESS.md`.

## Phase 9 — Multi-level retrieval engine — VERIFIED on fixtures, real Chrome and two public portals

Google Maps stays the company source; the engine only looks for vacancies of companies it is given.

| Level | What | Where | Status |
|---|---|---|---|
| 1 | Navigation memory (verified portal URL, learned path) | `retrieval_engine.py` L137, `portal_memory.py` | VERIFIED |
| 2 | Official ATS feed (Greenhouse, Lever, Ashby, SmartRecruiters with paging) | `retrieval_engine.py` L167, `ats_feeds.py` | VERIFIED (mocked); feeds live-tested earlier |
| 3 | Raw HTML over HTTP (validated redirects, size/type limits, pacing) | `http_fetcher.py` | VERIFIED, 2 live GETs |
| 4 | Complete DOM parsing (inactive tabs, collapsed accordions, details, tables, heading runs, JSON-LD) | `dom_parser.py`, `careers.py` | VERIFIED, both reported portals |
| 5 | Bounded career-link crawl (depth 3, 20 pages max; per mode 1/4, 2/10, 3/20) | `link_crawler.py` | VERIFIED (fixtures); sequential, not 5-concurrent |
| 6 | Web-search fallback | existing DuckDuckGo/Google lookup in `CareersScraper.discover_career_url` | REUSED, not extended |
| 7 | Browser rendering | `retrieval_engine.py` L172-200 | VERIFIED (fake browser) |
| 8 | Autonomous agent: tabs, accordions, same-URL state | `career_agent.py` | VERIFIED (fake browser + real Chrome on local fixtures) |

Escalation stops as soon as extraction is complete; partial results are always kept. Discovery and
filtering are reported separately (`NO_MATCHING_JOBS` vs `NO_VACANCIES` vs `EXTRACTION_FAILED` vs `PORTAL_NOT_FOUND`).

Not done: embedded non-JSON-LD JSON extraction, concurrent crawl, a new web-search provider, modal
content loaded by script, tested navigation on Workday/iCIMS/Taleo/SuccessFactors/Oracle/Zoho.
