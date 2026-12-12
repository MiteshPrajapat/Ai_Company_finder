"""
Company enrichment manager orchestrating website verification, career discovery,
job extraction & scoring, contact extraction, and database persistence.
"""

from datetime import datetime
import re
from typing import Optional, Callable, Dict, Any, List
from database.models import Company, Job, Contact, JobSource, merge_job
from database.repositories import CompaniesRepository, JobsRepository, ContactsRepository
from scrapers.website import WebsiteChecker
from scrapers.careers import CareersScraper
from scrapers.contacts import ContactsScraper
from scrapers.social import extract_social_links
from scrapers.linkedin_company_enricher import linkedin_enricher
from core.job_matcher import JobMatcher
from core.normalizer import JobNormalizer
from utils.logger import get_logger
from utils.url_utils import clean_url, extract_domain
from config.settings import settings

logger = get_logger("enrichment_manager")


class EnrichmentManager:
    """Orchestrates comprehensive enrichment for a single company."""

    def __init__(
        self,
        companies_repo: Optional[CompaniesRepository] = None,
        jobs_repo: Optional[JobsRepository] = None,
        contacts_repo: Optional[ContactsRepository] = None,
        browser_manager: Optional[Any] = None
    ):
        self.companies_repo = companies_repo or CompaniesRepository()
        self.jobs_repo = jobs_repo or JobsRepository()
        self.contacts_repo = contacts_repo or ContactsRepository()
        self.browser_manager = browser_manager
        self.normalizer = JobNormalizer()

        self.last_report: Dict[str, Any] = {}
        self.website_checker = WebsiteChecker()
        self.careers_scraper = CareersScraper(browser_manager=self.browser_manager)
        self.contacts_scraper = ContactsScraper()

    def enrich_company(
        self,
        company: Company,
        job_matcher: JobMatcher,
        step_callback: Optional[Callable[[Company, str, str], None]] = None,
        is_stopped: Optional[Callable[[], bool]] = None,
        enrich_career_portals: bool = True,
        enrich_linkedin_website: bool = True,
        search_mode: Optional[str] = None,
        intent: Optional[Any] = None,
        budget: Optional[Any] = None
    ) -> Company:
        """
        Executes granular enrichment pipeline for one company.
        Supports separate flags for Career Portal discovery and LinkedIn / Website contact enrichment.
        step_callback receives: (company, step_name, details_msg)
        """
        logger.info(f"--- Starting Enrichment for Company #{company.id}: {company.name} (Career: {enrich_career_portals}, LinkedIn/Web: {enrich_linkedin_website}) ---")
        company.enrichment_status = "ENRICHING"
        self.companies_repo.update_enrichment_status(company.id, "ENRICHING")

        def emit_step(step: str, details: str):
            if step_callback:
                step_callback(company, step, details)

        try:
            # -------------------------------------------------------------
            # STEP 1: LinkedIn Discovery & Website Fallback
            # -------------------------------------------------------------
            if enrich_linkedin_website:
                emit_step("LinkedIn & Website Enrich", f"Searching & Opening LinkedIn profile for '{company.name}'...")
                driver = self.browser_manager.get_driver() if (self.browser_manager and hasattr(self.browser_manager, "get_driver")) else None
                li_res = linkedin_enricher.full_enrichment_flow(
                    company_name=company.name,
                    company_linkedin_url=company.linkedin_url,
                    location=company.city or company.address,
                    driver=driver
                )
                if li_res.get("linkedin_url") and not company.linkedin_url:
                    company.linkedin_url = li_res["linkedin_url"]
                    emit_step("LinkedIn & Website Enrich", f"Linked profile: {company.linkedin_url}")
                if li_res.get("website") and not company.website_url:
                    company.website_url = li_res["website"]
                    company.website_domain = extract_domain(li_res["website"])
                    emit_step("LinkedIn & Website Enrich", f"Discovered official website: {company.website_url}")
                if li_res.get("phone") and not company.phone:
                    company.phone = li_res["phone"]
                    emit_step("LinkedIn & Website Enrich", f"Discovered phone: {company.phone}")
                if li_res.get("company_size") and not company.category:
                    company.category = li_res["company_size"]
                if li_res.get("industry") and not company.company_type:
                    company.company_type = li_res["industry"]

            # Website Liveness Check (if website exists)
            html = ""
            if company.website_url:
                emit_step("Website Checking", f"Verifying website: {company.website_url}")
                status, resolved_url, page_html = self.website_checker.check_liveness(company.website_url)
                company.website_status = status
                company.website_checked_at = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
                if resolved_url:
                    company.website_url = resolved_url
                    company.website_domain = extract_domain(resolved_url)
                html = page_html or ""

                if status == "LIVE" and html:
                    # Open in visible Chrome if browser manager exists
                    if self.browser_manager and company.website_url:
                        try:
                            browser_html = self.browser_manager.navigate(company.website_url, wait_seconds=1.5)
                            if browser_html and len(browser_html) > len(html):
                                html = browser_html
                        except Exception as e:
                            logger.debug(f"Live browser navigation to {company.website_url}: {e}")
                    emit_step("Website Checking", f"Website is LIVE ({len(html)} bytes)")
                else:
                    emit_step("Website Checking", f"Website status: {status}")
            else:
                emit_step("Website Checking", f"No website available for '{company.name}'")

            if is_stopped and is_stopped():
                company.enrichment_status = "STOPPED"
                self.companies_repo.upsert(company)
                return company

            # -------------------------------------------------------------
            # STEP 2: Company Type Detection & Social Profiles
            # -------------------------------------------------------------
            if html:
                meta = self.website_checker.detect_company_type_and_meta(html, company.company_type)
                if meta.get("detected_type") and not company.company_type:
                    company.company_type = meta["detected_type"]
                    company.company_type_source = meta.get("type_source")

                socials = extract_social_links(html)
                if socials.get("linkedin") and not company.linkedin_url:
                    company.linkedin_url = socials["linkedin"]
                if socials.get("facebook") and not company.facebook_url:
                    company.facebook_url = socials["facebook"]
                if socials.get("instagram") and not company.instagram_url:
                    company.instagram_url = socials["instagram"]
                if socials.get("twitter") and not company.twitter_url:
                    company.twitter_url = socials["twitter"]
                if socials.get("youtube") and not company.youtube_url:
                    company.youtube_url = socials["youtube"]
                if socials.get("github") and not company.github_url:
                    company.github_url = socials["github"]

            # LinkedIn Profile Enrichment (About Tab details)
            if enrich_linkedin_website and company.linkedin_url and (not company.phone or not company.category):
                emit_step("LinkedIn & Website Enrich", f"Checking LinkedIn About tab: {company.linkedin_url}")
                driver = self.browser_manager.get_driver() if (self.browser_manager and hasattr(self.browser_manager, "get_driver")) else None
                li_data = linkedin_enricher.enrich_from_linkedin_about(company.name, company.linkedin_url, driver=driver)
                if li_data.get("phone") and not company.phone:
                    company.phone = li_data["phone"]
                    emit_step("LinkedIn & Website Enrich", f"Found phone: {company.phone}")
                if li_data.get("company_size") and not company.category:
                    company.category = li_data["company_size"]
                if li_data.get("industry") and not company.company_type:
                    company.company_type = li_data["industry"]

            if is_stopped and is_stopped():
                company.enrichment_status = "STOPPED"
                self.companies_repo.upsert(company)
                return company

            # -------------------------------------------------------------
            # STEP 3 & 4: Career Portal Discovery & Job Openings (if enabled)
            # -------------------------------------------------------------
            career_html = None
            if enrich_career_portals:
                if company.website_url:
                    self._enrich_career_jobs(company, job_matcher, html, emit_step, is_stopped,
                                             search_mode, intent, budget)
                else:
                    emit_step("Career Portal Enrich", "Skipped career search (no website available)")
            else:
                emit_step("Career Portal Enrich", "Career Portal Discovery skipped by user filter")

            if is_stopped and is_stopped():
                company.enrichment_status = "STOPPED"
                self.companies_repo.upsert(company)
                return company

            # -------------------------------------------------------------
            # STEP 5: Website Contacts & HR Hunter (if enabled)
            # -------------------------------------------------------------
            if enrich_linkedin_website:
                extracted_contacts = []
                if company.website_url:
                    emit_step("LinkedIn & Website Enrich", f"Crawling website /contact and /careers for corporate emails on {company.website_url}...")
                    contact_page_url = self.contacts_scraper.discover_contact_url(
                        base_url=company.website_url,
                        homepage_html=html
                    )
                    extracted_contacts = self.contacts_scraper.extract_contacts(
                        company_id=company.id,
                        base_url=company.website_url,
                        homepage_html=html,
                        contact_page_url=contact_page_url,
                        career_page_html=career_html
                    )
                    emit_step("LinkedIn & Website Enrich", f"Found {len(extracted_contacts)} email(s) from website crawl")

                # If no contacts or few contacts discovered, run Smart OSINT HR Hunter
                if len(extracted_contacts) < 2:
                    emit_step("LinkedIn & Website Enrich", f"Hunting recruiter & HR emails for '{company.name}' via OSINT dorks...")
                    try:
                        from core.hr_email_hunter import hr_hunter
                        hunt_res = hr_hunter.hunt_hr_contacts(company.name, company.website_domain or company.website_url)
                        for cand in hunt_res.get("email_candidates", [])[:3]:
                            em = cand.get("email")
                            if em and not any(c.email.lower() == em.lower() for c in extracted_contacts):
                                extracted_contacts.append(Contact(
                                    company_id=company.id,
                                    email=em,
                                    email_type="hr",
                                    source_url="OSINT Recruiter Dork"
                                ))
                                emit_step("LinkedIn & Website Enrich", f"🎯 Discovered HR email: {em}")
                    except Exception as e:
                        logger.debug(f"OSINT hunter fallback note for {company.name}: {e}")

                # Persist contacts
                saved_contacts_count = 0
                for contact in extracted_contacts:
                    self.contacts_repo.upsert(contact)
                    saved_contacts_count += 1
                company.email_count = saved_contacts_count
                emit_step("LinkedIn & Website Enrich", f"Successfully saved {saved_contacts_count} verified email contact(s)")
            else:
                emit_step("LinkedIn & Website Enrich", "LinkedIn & Website Contact extraction skipped by user filter")

            # -------------------------------------------------------------
            # STEP 6: Mark Completed & Save
            # -------------------------------------------------------------
            company.enrichment_status = "COMPLETED"
            self.companies_repo.upsert(company)
            emit_step("Completed", f"Enrichment completed (Jobs: {company.job_count}, Contacts: {company.email_count})")
            logger.info(f"Successfully completed enrichment for {company.name}")

        except Exception as e:
            logger.error(f"Error enriching company {company.name}: {e}", exc_info=True)
            company.enrichment_status = "FAILED"
            self.companies_repo.upsert(company)
            emit_step("Failed", f"Error: {str(e)}")

        return company

    # ------------------------------------------------------------------
    # Career job discovery pipeline
    # ------------------------------------------------------------------
    @property
    def retrieval_engine(self):
        """One multi-level retrieval engine per manager (pooled HTTP client, shared scraper)."""
        engine = self.__dict__.get("_retrieval_engine")
        if engine is None or engine.scraper is not self.careers_scraper:
            from core.retrieval.retrieval_engine import IntelligentWebRetrievalEngine
            engine = IntelligentWebRetrievalEngine(self.careers_scraper)
            self.__dict__["_retrieval_engine"] = engine
        return engine

    def _enrich_career_jobs(self, company: Company, job_matcher: JobMatcher, html: str,
                            emit_step: Callable[[str, str], None], is_stopped: Optional[Callable[[], bool]],
                            search_mode: Optional[str], intent: Optional[Any], budget: Optional[Any]) -> None:
        """Retrieval engine (memory -> feed -> HTML/DOM -> crawl -> browser agent) -> validate/filter/dedupe -> save."""
        import time as _time
        from core.ai.portal_memory import PortalMemory

        stopped = is_stopped or (lambda: False)
        cfg = settings.get_config()
        mode = (search_mode or getattr(cfg, "search_mode", "smart") or "smart").lower()
        started = _time.monotonic()
        step = "Career Portal Enrich"
        memory = PortalMemory(self.companies_repo.db)
        report: Dict[str, Any] = {"company": company.name, "mode": mode, "portal_found": False,
                                  "platform": "custom", "pages_visited": 0, "ai_calls": 0, "tokens": 0,
                                  "cache_hits": 0, "jobs_discovered": 0, "relevant_jobs": 0,
                                  "duplicates_removed": 0, "filtered_out": 0, "outcome": None,
                                  "learned_path_used": False, "alternative_queries": []}
        self.last_report = report

        def browser_stage(career_url, platform, matcher):
            company.career_url, company.career_url_source = career_url, None
            return self._adaptive_discovery(company, matcher, career_url, platform, memory,
                                            emit_step, stopped, mode, intent, budget, report)

        result = self.retrieval_engine.discover_jobs(
            company, job_matcher, intent, budget, stopped, mode=mode, memory=memory, homepage_html=html,
            emit=lambda message: emit_step(step, message), browser_stage=browser_stage, report=report)
        diag = result.diagnostics
        report["diagnostics"] = diag
        # Pages read without a browser count as visited pages too.
        report["pages_visited"] = int(report.get("pages_visited", 0) or 0) + \
            int("http_html" in diag["retrieval_levels"]) + int(diag.get("pages_crawled", 0) or 0)
        for key in ("tabs_activated", "accordions_expanded", "browser_actions", "browser_action_failures",
                    "ai_decisions"):
            diag[key] = int(report.get(key, 0) or 0)
        for title in report.get("agent_discovered", []):
            if title.casefold() not in {item.casefold() for item in diag["discovered_titles"]}:
                diag["discovered_titles"].append(title)
        diag["rejected"] += [item for item in report.get("agent_rejected", [])
                             if (item["title"], item["stage"]) not in {(r["title"], r["stage"]) for r in diag["rejected"]}]
        cached_url = result.cached_url
        if "browser_agent" not in diag["retrieval_levels"]:
            company.career_url = result.career_url
            company.career_url_source = result.career_source
        else:   # the agent may have located the portal itself (source "ai_navigation")
            company.career_url_source = company.career_url_source or result.career_source
        company.career_status = "FOUND" if company.career_url else "UNKNOWN"
        extracted_jobs: List[Job] = result.jobs
        outcome = result.outcome
        career_url = company.career_url

        for job in extracted_jobs:
            if job.title.casefold() not in {item.casefold() for item in diag["discovered_titles"]}:
                diag["discovered_titles"].append(job.title)
        diag["total_discovered"] = max(len(diag["discovered_titles"]), diag.get("feed_count", 0), len(extracted_jobs))
        report["jobs_discovered"] = diag["total_discovered"]
        report["jobs_extracted"] = len(extracted_jobs)
        emit_step(step, "Validating salary and eligibility...")
        final_jobs = self._postprocess_jobs(extracted_jobs, company, intent, report)
        saved_jobs_count = 0
        for job in final_jobs:
            method = (getattr(job, "evidence", {}) or {}).get("method") or job.source or "career_portal"
            job.source = "career_portal"
            job.company_id = company.id
            job.normalized_title = self.normalizer.normalize_job_title(job.title)
            job.skills = self.normalizer.extract_skills(f"{job.title} {job.description or ''} {job.requirements or ''}")
            job.sources = [JobSource(job_id=job.id or 0, source="career_portal",
                                     source_url=job.job_url or career_url or company.website_url,
                                     source_job_id=job.external_job_id, is_primary=True)]
            try:
                self.jobs_repo.upsert(job)
            except Exception as exc:   # one bad row must not lose the rest of the company's vacancies
                logger.warning("Could not save job '%s' for %s: %s", job.title, company.name, exc)
                _count_rejection(diag, job.title, "database", f"not saved: {type(exc).__name__}")
                continue
            memory.save_evidence(job.id, {**(getattr(job, "evidence", {}) or {}), "method": method},
                                 job.job_url or career_url or company.website_url, method)
            saved_jobs_count += 1
        company.job_count = saved_jobs_count
        report["relevant_jobs"] = saved_jobs_count
        if company.career_url and company.career_status != "FOUND":
            company.career_status = "FOUND"
        report["portal_found"] = report["portal_found"] or bool(company.career_url)
        if saved_jobs_count and company.career_url:
            memory.success(company.company_key, company.career_url)
        elif cached_url:
            memory.failure(company.company_key)

        # Final outcome: discovery and filtering are reported separately.
        for item in diag["rejected"]:
            if item["stage"] in ("profession", "validation"):
                diag["rejections"][item["stage"]] = diag["rejections"].get(item["stage"], 0) + 1
        discovered = diag["total_discovered"]
        if outcome != "CANCELLED":
            if saved_jobs_count and outcome not in ("SUCCESS", "PARTIAL_SUCCESS"):
                outcome = "PARTIAL_SUCCESS"
            elif not saved_jobs_count and discovered and outcome in ("SUCCESS", "PARTIAL_SUCCESS", "NO_VACANCIES", None):
                outcome = "NO_MATCHING_JOBS"
            elif not saved_jobs_count and not discovered and not company.career_url and \
                    outcome in ("EXTRACTION_FAILED", "PORTAL_UNSUPPORTED", None):
                outcome = "PORTAL_NOT_FOUND"   # nothing to extract from: more precise than a failed extraction
        try:
            displayed = len(self.jobs_repo.get_by_company(company.id)) if company.id else saved_jobs_count
        except Exception:
            displayed = saved_jobs_count
        diag.update({"saved": saved_jobs_count, "displayed": displayed, "outcome": outcome,
                     "duplicates": report.get("duplicates_removed", 0),
                     "stop_reason": report.get("stop_reason") or diag.get("stop_reason") or "",
                     "ai_calls": report["ai_calls"], "tokens": report["tokens"]})
        diag["explanation"] = _explain_result(diag, saved_jobs_count, outcome)
        company.discovery_outcome = outcome
        company.jobs_discovered = discovered
        report["outcome"] = outcome
        report["duration_seconds"] = round(_time.monotonic() - started, 2)
        try:
            memory.record_compatibility(company.company_key, extract_domain(company.career_url or company.website_url) or "",
                                        report["platform"], mode, outcome, saved_jobs_count,
                                        report["pages_visited"], report["ai_calls"], report["tokens"],
                                        report["duration_seconds"], report.get("stop_reason", ""),
                                        jobs_discovered=discovered, diagnostics=diag)
        except Exception as exc:
            logger.debug("Compatibility record skipped for %s: %s", company.name, exc)
        suffix = " Search completed with partial results." if outcome == "PARTIAL_SUCCESS" else ""
        found = f" {discovered} vacancies discovered on the portal." if discovered > saved_jobs_count else ""
        emit_step(step, f"Extracted {saved_jobs_count} matching job opening(s) [{outcome}].{suffix}{found}"
                        + (f" {diag['explanation']}" if diag["explanation"] else ""))

    def _adaptive_discovery(self, company, job_matcher, career_url, platform, memory, emit_step, stopped,
                            mode, intent, budget, report):
        from core.ai.career_agent import CareerAgent, SearchOutcome, configured_model
        from core.ai.llm_runtime import InMemoryAIBudget, StructuredInvoker
        from core.ai.portal_memory import SearchAIBudget
        from core.ai.search_intent import expand_queries
        from browser.browser_manager import BrowserManager

        step = "Career Portal Enrich"
        cfg = settings.get_config()
        model = configured_model()
        deep = mode == "deep"
        scale = 2 if deep else 1
        if budget is None:
            budget = SearchAIBudget(self.companies_repo.db, company.search_id, cfg.ai_search_token_budget,
                                    cfg.ai_search_call_budget, cfg.ai_search_max_seconds) if company.search_id else \
                InMemoryAIBudget(cfg.ai_search_token_budget, cfg.ai_search_call_budget, cfg.ai_search_max_seconds)
        profession = job_matcher.custom_profession or job_matcher.profession
        locations = list(getattr(intent, "locations", None) or [])
        location = company.city or (locations[0] if locations else "")
        filters = _intent_filters(intent)
        navigation = memory.get_navigation(company.company_key)
        start_url = career_url or company.website_url
        learned_start = None
        if navigation and navigation.get("search_url"):
            learned_start = navigation["search_url"]
        elif memory.get_search_url(company.company_key):
            learned_start = memory.get_search_url(company.company_key)
        hints = (navigation or {}).get("hints", [])
        if learned_start or hints:
            emit_step(step, "Reusing learned navigation path...")
            report["learned_path_used"] = True
        agent_browser = self.browser_manager or BrowserManager()
        jobs: Dict[str, Job] = {}
        outcome = None
        variants: List[str] = []

        def run(url: str, query: str):
            agent = CareerAgent(agent_browser, model=model, cancelled=stopped, memory=memory, budget=budget,
                                deterministic=True, hints=hints, locations=locations, filters=filters,
                                query_variants=getattr(job_matcher, "variants", None),
                                max_steps=cfg.ai_navigation_steps * scale, max_calls=cfg.ai_navigation_calls * scale,
                                max_tokens=cfg.ai_navigation_tokens * scale, max_seconds=cfg.ai_company_max_seconds,
                                detail_pages=cfg.ai_detail_pages if deep else 0, explore_details=deep)
            result = agent.run(url, company.name, query, location)
            metrics = result.get("metrics", {})
            for key in ("pages_visited", "ai_calls", "tokens", "cache_hits", "tabs_activated",
                        "accordions_expanded", "browser_actions", "browser_action_failures"):
                report[key] = report.get(key, 0) + int(metrics.get(key, 0) or 0)
            report["ai_decisions"] = report.get("ai_decisions", 0) + int(metrics.get("model_actions", 0) or 0)
            found = result.get("discovery") or {}
            report["agent_discovered"] = list(dict.fromkeys(report.get("agent_discovered", []) + found.get("discovered", [])))
            report["agent_rejected"] = report.get("agent_rejected", []) + found.get("rejected", [])
            report["stop_reason"] = result.get("stop_reason", "")
            report["search_ai_budget"] = metrics.get("search_ai_budget")
            return result

        try:
            if not model:
                emit_step(step, "AI model not configured; using deterministic navigation only")
            emit_step(step, "Analyzing career site navigation...")
            discovery = run(learned_start or start_url, profession)
            if learned_start and learned_start != start_url and not discovery.get("jobs") and \
                    discovery.get("outcome") not in (SearchOutcome.CANCELLED, SearchOutcome.BUDGET_EXHAUSTED):
                emit_step(step, "Learned path is outdated; re-discovering the portal...")
                memory.path_failure(company.company_key)
                discovery = run(start_url, profession)
            for job in discovery.get("jobs", []):
                merge_job(jobs, job)
            outcome = discovery.get("outcome")
            portal_url = discovery.get("portal_url")
            if portal_url and platform == "custom" and portal_url != start_url:
                emit_step(step, f"Opening external recruitment website... {portal_url}")
            search_entry = discovery.get("search_entry_url")
            if search_entry:
                emit_step(step, "Analyzing search interface...")
            if not jobs and search_entry and not stopped() and outcome not in (
                    SearchOutcome.CANCELLED, SearchOutcome.BUDGET_EXHAUSTED, SearchOutcome.ACCESS_RESTRICTED,
                    SearchOutcome.AUTHENTICATION_REQUIRED, SearchOutcome.HUMAN_INTERVENTION_REQUIRED):
                invoker = StructuredInvoker(model, memory=memory, budget=budget, cancelled=stopped) if deep and model else None
                variants = expand_queries(profession, limit=max(0, cfg.ai_max_query_variants) * scale, invoker=invoker,
                                          intent=intent)
                for variant in variants:
                    if stopped() or jobs:
                        break
                    emit_step(step, f"Searching alternative job titles: {variant}")
                    report["alternative_queries"].append(variant)
                    alt = run(search_entry, variant)
                    for job in alt.get("jobs", []):
                        merge_job(jobs, job)
                    if alt.get("jobs"):
                        discovery, outcome = alt, alt.get("outcome")
            if discovery.get("metrics", {}).get("detail_pages_visited"):
                emit_step(step, "Extracting additional result pages and job details...")
            if jobs:
                if not career_url and portal_url:
                    company.career_url = portal_url
                    company.career_url_source = "ai_navigation"
                    company.career_status = "FOUND"
                visited = discovery.get("visited_urls") or []
                if visited:
                    from scrapers.ats_feeds import detect_platform
                    memory.save_path(company.company_key, visited, discovery.get("search_entry_url"),
                                     hints=discovery.get("path_hints") or None,
                                     platform=detect_platform(portal_url or visited[-1])[0],
                                     domain=extract_domain(visited[-1]),
                                     pagination_strategy="next_control" if discovery.get("pages_paginated") else None,
                                     extraction_strategy="ai_navigation")
            metrics = discovery.get("metrics", {})
            usage = report.get("search_ai_budget") or {}
            budget_detail = (f", search total {usage.get('calls', 0)} calls / "
                             f"{usage.get('actual_tokens', 0) + usage.get('reserved_tokens', 0)} tokens / "
                             f"{usage.get('cache_hits', 0)} cache hits" if usage else "")
            emit_step(step, f"AI navigation: {report['pages_visited']} pages, {len(jobs)} jobs, "
                            f"{report['ai_calls']} calls, {report['tokens']} tokens, "
                            f"{metrics.get('heuristic_actions', 0)} deterministic steps{budget_detail}; "
                            f"{discovery.get('stop_reason', 'budget reached')}")
        except Exception as exc:
            logger.warning("AI career navigation failed for %s: %s", company.name, exc)
            outcome = outcome or "EXTRACTION_FAILED"
            report["stop_reason"] = f"navigation error: {type(exc).__name__}"
        finally:
            if agent_browser is not self.browser_manager:
                agent_browser.close()
        return list(jobs.values()), outcome

    def _postprocess_jobs(self, jobs: List[Job], company: Company, intent: Optional[Any],
                          report: Dict[str, Any]) -> List[Job]:
        """Normalize, validate, filter and deduplicate before persistence."""
        from core.job_filters import annotate_job, evaluate_job
        from notifications.identity import canonical_url

        diag = report.setdefault("diagnostics", {"rejections": {}, "rejected": []})
        unique: Dict[str, Job] = {}
        filtered = invalid = duplicates = 0
        # A link used by several different titles (the listing page, one shared apply form)
        # is not a job identity.
        titles_by_url: Dict[str, set] = {}
        for job in jobs:
            if job.job_url and not job.job_url.lower().startswith(("http://", "https://")):
                job.job_url = None
            titles_by_url.setdefault(canonical_url(job.job_url) or "", set()).add(" ".join(job.title.split()).casefold())
        for job in jobs:
            if not is_plausible_job_title(job.title):
                invalid += 1
                _count_rejection(diag, job.title, "invalid", "not a plausible job title")
                continue
            url = canonical_url(job.job_url)
            if not url or len(titles_by_url.get(url, ())) > 1 or \
                    (company.career_url and url == canonical_url(company.career_url)):
                job.url_shared = True
            annotate_job(job)
            if intent is not None and getattr(intent, "has_filters", lambda: False)():
                verdict = evaluate_job(job, intent)
                evidence = dict(getattr(job, "evidence", {}) or {})
                evidence["eligibility"] = verdict.status
                if verdict.reasons:
                    evidence["eligibility_reasons"] = "; ".join(verdict.reasons)[:300]
                job.evidence = evidence
                if not verdict.keep:
                    filtered += 1
                    failed = [rule for rule, ok in verdict.confirmed.items() if ok is False] or \
                        [rule for rule in verdict.unknown[:1]] or ["eligibility"]
                    _count_rejection(diag, job.title, failed[0], "; ".join(verdict.reasons)[:200])
                    continue
            title = " ".join(job.title.split()).casefold()
            location = (job.location or "").strip().casefold()
            key = f"{url}|{title}|{location}" if job.url_shared else (url or f"{title}|{location}")
            if key in unique:
                existing = unique[key]
                for name in ("description", "location", "salary", "experience", "employment_type",
                             "department", "posted_date", "work_mode"):
                    if not getattr(existing, name) and getattr(job, name):
                        setattr(existing, name, getattr(job, name))
                duplicates += 1
                continue
            unique[key] = job
        report["duplicates_removed"] = report.get("duplicates_removed", 0) + duplicates
        report["invalid_rejected"] = report.get("invalid_rejected", 0) + invalid
        report["filtered_out"] = report.get("filtered_out", 0) + filtered
        return list(unique.values())


def _count_rejection(diag: Dict[str, Any], title: str, stage: str, reason: str) -> None:
    diag.setdefault("rejections", {})[stage] = diag.setdefault("rejections", {}).get(stage, 0) + 1
    if len(diag.setdefault("rejected", [])) < 80:
        diag["rejected"].append({"title": (title or "")[:80], "stage": stage, "reason": reason})


def _explain_result(diag: Dict[str, Any], saved: int, outcome: Optional[str]) -> str:
    """One sentence that explains a zero-job result from recorded facts only."""
    if saved:
        return ""
    discovered = diag.get("total_discovered", 0)
    if outcome == "CANCELLED":
        return "Search was cancelled before extraction finished."
    if discovered:
        counts = ", ".join(f"{count} by {stage}" for stage, count in sorted(diag.get("rejections", {}).items()))
        return f"{discovered} vacancies were found but none matched the search" + (f" (rejected: {counts})." if counts else ".")
    if outcome == "NO_VACANCIES":
        return "The career page states that there are no current openings."
    if not diag.get("career_page_detected"):
        return "No career page was found for this company."
    reason = diag.get("stop_reason") or "no vacancy structure was recognised on the career page"
    pending = diag.get("unexplored_sections", 0)
    return f"No vacancies could be extracted ({reason})" + (f"; {pending} interactive section(s) were not explored." if pending else ".")


GENERIC_TITLES = re.compile(
    r"^(?:careers?|jobs?|join\s+us|apply(?:\s+now)?|view\s+(?:all\s+)?jobs|search\s+jobs|open\s+positions|"
    r"learn\s+more|read\s+more|next(?:\s+page)?|load\s+more|home|about(?:\s+us)?|contact(?:\s+us)?|"
    r"current\s+openings|opportunities|see\s+all|explore)$", re.I)


def is_plausible_job_title(title: Optional[str]) -> bool:
    text = " ".join((title or "").split())
    return 3 <= len(text) <= 160 and not GENERIC_TITLES.match(text) and not re.fullmatch(r"[\d\W]+", text)


def _intent_filters(intent: Optional[Any]) -> List[str]:
    if intent is None:
        return []
    values: List[str] = []
    employment = getattr(intent, "employment_type", None)
    values += {"internship": ["Internship", "Intern"], "full_time": ["Full Time", "Full-time"],
               "part_time": ["Part Time", "Part-time"], "contract": ["Contract"]}.get(employment, [])
    for mode in getattr(intent, "work_modes", None) or []:
        values += {"remote": ["Remote"], "hybrid": ["Hybrid"], "onsite": ["On-site", "Onsite", "Office"]}[mode]
    if getattr(intent, "experience_level", None) == "fresher":
        values += ["Fresher", "Entry Level", "Entry-level", "Graduate"]
    return values
