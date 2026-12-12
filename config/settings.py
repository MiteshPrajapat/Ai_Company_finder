"""
Centralized settings management for Job Finder AI.
Supports .env overrides, default fallbacks, and PyQt6 QSettings persistence.
"""

import os
from pathlib import Path
from dataclasses import dataclass, asdict, field
from typing import Literal
from dotenv import load_dotenv
from PyQt6.QtCore import QSettings

# Load environment variables
load_dotenv()

# App directories
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
RESUMES_DIR = DATA_DIR / "resumes"
RESUMES_DIR.mkdir(parents=True, exist_ok=True)
LOGS_DIR = BASE_DIR / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)
CHROME_PROFILE_DIR = DATA_DIR / "chrome_profile"
CHROME_PROFILE_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_DB_PATH = str(DATA_DIR / "job_finder.db")


@dataclass
class AppConfig:
    app_name: str = "Job Finder AI"
    database_path: str = DEFAULT_DB_PATH
    browser_type: str = "chrome"
    headless: bool = False
    chrome_profile_path: str = str(CHROME_PROFILE_DIR)
    request_timeout: int = 30
    page_timeout: int = 30
    relevance_threshold: int = 50
    max_concurrent_workers: int = 3
    ai_navigation_steps: int = 10
    ai_navigation_calls: int = 8
    ai_navigation_tokens: int = 8000
    ai_navigation_output_tokens: int = 512
    ai_reasoning_effort: str = "low"  # low, medium, high or "" to leave the model default
    ai_search_token_budget: int = 20000
    ai_search_call_budget: int = 60
    ai_search_max_seconds: int = 900
    ai_company_max_seconds: int = 240
    ai_max_concurrent_model_calls: int = 2
    ai_model_max_attempts: int = 3
    ai_request_timeout: int = 45
    ai_cache_ttl_hours: int = 24
    ai_cache_max_entries: int = 5000
    ai_max_query_variants: int = 3
    ai_detail_pages: int = 3
    ai_domain_min_interval: float = 0.5
    ai_max_section_interactions: int = 12   # tabs/accordions operated per company run
    crawl_enabled: bool = True
    crawl_max_depth: int = 3
    crawl_max_pages: int = 20
    retrieval_request_timeout: int = 15
    ai_browser_network_guard: bool = True
    max_concurrent_company_searches: int = 1
    search_mode: str = "smart"  # fast, smart, deep
    delay_between_requests: float = 1.5
    search_engine_fallback: str = "auto"  # 'google', 'duckduckgo', 'auto'
    google_places_api_key: str = field(default="", repr=False)
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
    # AI & OpenRouter Settings
    openrouter_api_key: str = ""
    openrouter_model: str = "nvidia/nemotron-3.5-lightning:free"
    auto_detect_hr_email: bool = True
    email_tone: str = "Professional & Concise"
    # Candidate Profile Info
    user_full_name: str = ""
    user_email: str = ""
    user_phone: str = ""
    user_linkedin: str = ""
    user_portfolio: str = ""
    default_resume_id: int = 0


class SettingsManager:
    """Manages application settings persistence and runtime access."""
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(SettingsManager, cls).__new__(cls)
            cls._instance._init_settings()
        return cls._instance

    def _init_settings(self):
        self.qsettings = QSettings("JobFinderAI", "JobFinderApp")
        self.config = AppConfig(
            app_name=os.getenv("APP_NAME", "Job Finder AI"),
            database_path=str((BASE_DIR / os.getenv("DATABASE_PATH", DEFAULT_DB_PATH)).resolve()),
            browser_type=self.qsettings.value("browser_type", os.getenv("BROWSER_TYPE", "chrome"), type=str),
            headless=self.qsettings.value("headless", os.getenv("BROWSER_HEADLESS", "false").lower() == "true", type=bool),
            chrome_profile_path=self.qsettings.value("chrome_profile_path", os.getenv("CHROME_PROFILE_PATH", str(CHROME_PROFILE_DIR)), type=str),
            request_timeout=self.qsettings.value("request_timeout", int(os.getenv("REQUEST_TIMEOUT", "30")), type=int),
            page_timeout=self.qsettings.value("page_timeout", int(os.getenv("PAGE_TIMEOUT", "30")), type=int),
            relevance_threshold=self.qsettings.value("relevance_threshold", int(os.getenv("RELEVANCE_THRESHOLD", "50")), type=int),
            max_concurrent_workers=self.qsettings.value("max_concurrent_workers", int(os.getenv("MAX_CONCURRENT_WORKERS", "3")), type=int),
            ai_navigation_steps=self.qsettings.value("ai_navigation_steps", int(os.getenv("AI_NAVIGATION_STEPS", "10")), type=int),
            ai_navigation_calls=self.qsettings.value("ai_navigation_calls", int(os.getenv("AI_NAVIGATION_CALLS", "8")), type=int),
            ai_navigation_tokens=self.qsettings.value("ai_navigation_tokens", int(os.getenv("AI_NAVIGATION_TOKENS", "8000")), type=int),
            ai_navigation_output_tokens=self.qsettings.value("ai_navigation_output_tokens", int(os.getenv("AI_NAVIGATION_OUTPUT_TOKENS", "512")), type=int),
            ai_search_token_budget=self.qsettings.value("ai_search_token_budget", int(os.getenv("AI_SEARCH_TOKEN_BUDGET", "20000")), type=int),
            ai_search_call_budget=self.qsettings.value("ai_search_call_budget", int(os.getenv("AI_SEARCH_CALL_BUDGET", "60")), type=int),
            ai_search_max_seconds=self.qsettings.value("ai_search_max_seconds", int(os.getenv("AI_SEARCH_MAX_SECONDS", "900")), type=int),
            ai_company_max_seconds=self.qsettings.value("ai_company_max_seconds", int(os.getenv("AI_COMPANY_MAX_SECONDS", "240")), type=int),
            ai_max_concurrent_model_calls=self.qsettings.value("ai_max_concurrent_model_calls", int(os.getenv("AI_MAX_CONCURRENT_MODEL_CALLS", "2")), type=int),
            ai_reasoning_effort=self.qsettings.value("ai_reasoning_effort", os.getenv("AI_REASONING_EFFORT", "low"), type=str),
            ai_request_timeout=self.qsettings.value("ai_request_timeout", int(os.getenv("AI_REQUEST_TIMEOUT", "45")), type=int),
            ai_model_max_attempts=self.qsettings.value("ai_model_max_attempts", int(os.getenv("AI_MODEL_MAX_ATTEMPTS", "3")), type=int),
            ai_cache_ttl_hours=self.qsettings.value("ai_cache_ttl_hours", int(os.getenv("AI_CACHE_TTL_HOURS", "24")), type=int),
            ai_cache_max_entries=self.qsettings.value("ai_cache_max_entries", int(os.getenv("AI_CACHE_MAX_ENTRIES", "5000")), type=int),
            ai_max_query_variants=self.qsettings.value("ai_max_query_variants", int(os.getenv("AI_MAX_QUERY_VARIANTS", "3")), type=int),
            ai_detail_pages=self.qsettings.value("ai_detail_pages", int(os.getenv("AI_DETAIL_PAGES", "3")), type=int),
            ai_domain_min_interval=self.qsettings.value("ai_domain_min_interval", float(os.getenv("AI_DOMAIN_MIN_INTERVAL", "0.5")), type=float),
            ai_max_section_interactions=self.qsettings.value("ai_max_section_interactions", int(os.getenv("AI_MAX_SECTION_INTERACTIONS", "12")), type=int),
            crawl_enabled=self.qsettings.value("crawl_enabled", os.getenv("CRAWL_ENABLED", "true").lower() == "true", type=bool),
            crawl_max_depth=self.qsettings.value("crawl_max_depth", int(os.getenv("CRAWL_MAX_DEPTH", "3")), type=int),
            crawl_max_pages=self.qsettings.value("crawl_max_pages", int(os.getenv("CRAWL_MAX_PAGES", "20")), type=int),
            retrieval_request_timeout=self.qsettings.value("retrieval_request_timeout", int(os.getenv("RETRIEVAL_REQUEST_TIMEOUT", "15")), type=int),
            ai_browser_network_guard=self.qsettings.value("ai_browser_network_guard", os.getenv("AI_BROWSER_NETWORK_GUARD", "true").lower() == "true", type=bool),
            max_concurrent_company_searches=self.qsettings.value("max_concurrent_company_searches", int(os.getenv("MAX_CONCURRENT_COMPANY_SEARCHES", "1")), type=int),
            search_mode=self.qsettings.value("search_mode", os.getenv("SEARCH_MODE", "smart"), type=str),
            delay_between_requests=self.qsettings.value("delay_between_requests", float(os.getenv("DELAY_BETWEEN_REQUESTS", "1.5")), type=float),
            search_engine_fallback=self.qsettings.value("search_engine_fallback", os.getenv("SEARCH_ENGINE_FALLBACK", "auto"), type=str),
            google_places_api_key=os.getenv("GOOGLE_PLACES_API_KEY", ""),
            # AI / OpenRouter
            openrouter_api_key=self.qsettings.value("openrouter_api_key", os.getenv("OPENROUTER_API_KEY", ""), type=str),
            openrouter_model=(
                "nvidia/nemotron-3.5-lightning:free"
                if self.qsettings.value("openrouter_model", "", type=str) == "google/gemini-2.0-flash-exp:free"
                else self.qsettings.value("openrouter_model", os.getenv("OPENROUTER_MODEL", "nvidia/nemotron-3.5-lightning:free"), type=str)
            ),
            auto_detect_hr_email=self.qsettings.value("auto_detect_hr_email", True, type=bool),
            email_tone=self.qsettings.value("email_tone", "Professional & Concise", type=str),
            # Candidate profile
            user_full_name=self.qsettings.value("user_full_name", os.getenv("USER_FULL_NAME", ""), type=str),
            user_email=self.qsettings.value("user_email", os.getenv("USER_EMAIL", ""), type=str),
            user_phone=self.qsettings.value("user_phone", os.getenv("USER_PHONE", ""), type=str),
            user_linkedin=self.qsettings.value("user_linkedin", os.getenv("USER_LINKEDIN", ""), type=str),
            user_portfolio=self.qsettings.value("user_portfolio", os.getenv("USER_PORTFOLIO", ""), type=str),
            default_resume_id=self.qsettings.value("default_resume_id", 0, type=int),
        )

    def save_settings(self, **kwargs):
        """Updates and persists runtime settings."""
        for key, value in kwargs.items():
            if hasattr(self.config, key):
                setattr(self.config, key, value)
                self.qsettings.setValue(key, value)
        self.qsettings.sync()

    def get_config(self) -> AppConfig:
        return self.config


settings = SettingsManager()
