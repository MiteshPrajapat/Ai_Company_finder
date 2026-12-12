"""Application service shared by MCP tools for intelligent company job searches.

It reuses ``WorkflowManager.enrich_companies`` (the same path as the desktop
UI) and only adds a thread-safe registry for background runs, status and
cooperative cancellation. No business rules live in the MCP handlers.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from database.database import Database
from database.models import SearchSession
from database.repositories import CompaniesRepository, ContactsRepository, JobsRepository
from utils.logger import get_logger

logger = get_logger("search_service")
MAX_EVENTS = 200
MAX_FINISHED = 50


class SearchRegistry:
    def __init__(self):
        self._lock = threading.Lock()
        self._runs: Dict[str, Dict[str, Any]] = {}

    def create(self, query: str, mode: str, company_ids: List[int]) -> Dict[str, Any]:
        run = {"search_id": uuid.uuid4().hex[:12], "query": query, "mode": mode, "company_ids": company_ids,
               "status": "running", "started_at": time.time(), "finished_at": None, "events": [],
               "stats": None, "jobs": [], "error": None, "cancel": threading.Event()}
        with self._lock:
            finished = [key for key, value in self._runs.items() if value["status"] != "running"]
            for key in finished[:-MAX_FINISHED] if len(finished) > MAX_FINISHED else []:
                self._runs.pop(key, None)
            self._runs[run["search_id"]] = run
        return run

    def get(self, search_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._runs.get(search_id)

    def event(self, run: Dict[str, Any], message: str):
        with self._lock:
            run["events"].append({"at": round(time.time() - run["started_at"], 2), "message": message[:300]})
            del run["events"][:-MAX_EVENTS]

    def finish(self, run: Dict[str, Any], status: str, **values):
        with self._lock:
            run.update(values)
            run["status"] = status
            run["finished_at"] = time.time()

    def snapshot(self, run: Dict[str, Any], events: int = 20) -> Dict[str, Any]:
        with self._lock:
            return {key: (value[-events:] if key == "events" else value) for key, value in run.items()
                    if key != "cancel"}


registry = SearchRegistry()


class DiscoveryService:
    def __init__(self, db_factory: Callable[[], Database] = Database, workflow_factory=None):
        self.db_factory = db_factory
        self.workflow_factory = workflow_factory

    def _workflow(self, db: Database):
        if self.workflow_factory:
            return self.workflow_factory(db)
        from browser.browser_manager import BrowserManager
        from core.workflow_manager import WorkflowManager
        return WorkflowManager(browser_manager=BrowserManager(headless=True),
                               companies_repo=CompaniesRepository(db), jobs_repo=JobsRepository(db),
                               contacts_repo=ContactsRepository(db))

    def _companies(self, db: Database, company_ids: Optional[List[int]], max_companies: int):
        repo = CompaniesRepository(db)
        if company_ids:
            companies = [repo.get_by_id(int(company_id)) for company_id in company_ids]
        else:
            companies = [company for company in repo.get_companies() if company.website_url]
        return [company for company in companies if company and company.website_url][:max(1, max_companies)]

    def run(self, query: str, company_ids: Optional[List[int]] = None, mode: str = "smart",
            max_companies: int = 5, profession: Optional[str] = None, background: bool = False) -> Dict[str, Any]:
        mode = mode if mode in ("fast", "smart", "deep") else "smart"
        db = self.db_factory()
        companies = self._companies(db, company_ids, max_companies)
        run = registry.create(query or profession or "", mode, [company.id for company in companies])
        if not companies:
            registry.finish(run, "failed", error="No saved companies with a website match the request")
            return registry.snapshot(run)
        if background:
            thread = threading.Thread(target=self._execute, args=(run, companies, query, profession, mode),
                                      name=f"mcp-search-{run['search_id']}", daemon=True)
            thread.start()
            return registry.snapshot(run, events=5)
        self._execute(run, companies, query, profession, mode)
        return registry.snapshot(run)

    def _execute(self, run, companies, query, profession, mode):
        from core.ai.search_intent import parse_intent_rules
        from core.job_matcher import JobMatcher
        db = self.db_factory()
        workflow = None
        try:
            workflow = self._workflow(db)
            intent = None
            if query:
                intent, _budget = workflow._search_context(SearchSession(natural_query=query, search_mode=mode))
            target = profession or (intent.professions[0] if intent and intent.professions else None) \
                or (parse_intent_rules(query).professions[:1] or [query])[0]
            session = SearchSession(profession=target, enrich_enabled=True, enrich_career_portals=True,
                                    enrich_linkedin_website=False, search_mode=mode, natural_query=query)
            session.intent = intent
            registry.event(run, f"Searching {len(companies)} companies for '{target}' ({mode})")
            matcher = JobMatcher(profession=target)
            enriched = workflow.enrich_companies(
                companies, session, matcher,
                on_progress_update=lambda _c, _t, message: registry.event(run, message),
                on_enrichment_step=lambda company, _step, details: registry.event(run, f"{company.name}: {details}"),
                is_stopped=run["cancel"].is_set)
            jobs_repo = JobsRepository(db)
            jobs = []
            for company in enriched:
                for job in jobs_repo.get_by_company(company.id):
                    jobs.append({"id": job.id, "company": company.name, "title": job.title, "url": job.job_url,
                                 "location": job.location, "salary": job.salary,
                                 "employment_type": job.employment_type, "relevance_score": job.relevance_score})
            stats = workflow.last_search_stats
            try:
                from core.ai.portal_memory import PortalMemory
                PortalMemory(db).save_search_stats(f"mcp-{run['search_id']}", stats)
            except Exception as exc:
                logger.debug("MCP search statistics not saved: %s", exc)
            status = "cancelled" if run["cancel"].is_set() else "completed"
            registry.finish(run, status, stats=stats, jobs=jobs[:200],
                            intent=intent.model_dump(exclude_none=True) if intent else None)
        except Exception as exc:
            logger.warning("MCP search %s failed: %s", run["search_id"], exc, exc_info=True)
            registry.finish(run, "failed", error=f"{type(exc).__name__}: {exc}"[:300])
        finally:
            if workflow is not None:
                try:
                    workflow.close_worker_browsers()
                    workflow.browser_manager.close()
                except Exception as exc:
                    logger.debug("Search browser cleanup failed: %s", exc)

    @staticmethod
    def status(search_id: str) -> Optional[Dict[str, Any]]:
        run = registry.get(search_id)
        return registry.snapshot(run) if run else None

    @staticmethod
    def cancel(search_id: str) -> bool:
        run = registry.get(search_id)
        if not run or run["status"] != "running":
            return False
        run["cancel"].set()
        registry.event(run, "Cancellation requested")
        return True
