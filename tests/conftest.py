"""Shared test configuration: no real waiting on the per-domain limiter and no real HTTP.

Tests that exercise the HTTP retrieval level install their own fetcher on the engine.
"""

import pytest

from config.settings import settings


@pytest.fixture(autouse=True)
def _fast_domain_rate_limit(monkeypatch):
    monkeypatch.setattr(settings.get_config(), "ai_domain_min_interval", 0.0)


@pytest.fixture(autouse=True)
def _no_network_fetch(monkeypatch):
    from core.retrieval.http_fetcher import FetchResult, HttpFetcher
    monkeypatch.setattr(HttpFetcher, "fetch",
                        lambda self, url, cancelled=None, retries=1: FetchResult(url, error="network disabled in tests"))
