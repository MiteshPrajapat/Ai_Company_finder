"""Lightweight, bounded HTML retrieval (retrieval level 3).

One pooled client per fetcher, validated redirects, HTML-only responses,
response size limit, bounded retries, per-domain pacing and cancellation.
Used before any browser is started so static sites never need Selenium.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urljoin, urlsplit

import httpx

from config.settings import settings

MAX_BYTES = 3_000_000
MAX_REDIRECTS = 5
RETRY_STATUS = {429, 500, 502, 503, 504}


@dataclass
class FetchResult:
    url: str
    html: Optional[str] = None
    status: int = 0
    error: str = ""
    elapsed: float = 0.0

    @property
    def ok(self) -> bool:
        return bool(self.html)


def decode_html(body: bytes, declared: Optional[str] = None) -> str:
    """Strict UTF-8 first; pages that declare UTF-8 but ship Windows-1252 bytes fall back cleanly."""
    for encoding in filter(None, [declared, "utf-8", "cp1252"]):
        try:
            return body.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return body.decode("utf-8", errors="replace")


class HttpFetcher:
    def __init__(self, timeout: Optional[float] = None, validate: Optional[Callable[[str], bool]] = None,
                 min_interval: Optional[float] = None):
        cfg = settings.get_config()
        self.timeout = float(timeout or getattr(cfg, "retrieval_request_timeout", 15))
        self.min_interval = float(getattr(cfg, "ai_domain_min_interval", 0.5) if min_interval is None else min_interval)
        self.user_agent = cfg.user_agent
        self._validate = validate
        self._client: Optional[httpx.Client] = None
        self._lock = threading.Lock()
        self._next: dict[str, float] = {}
        self.requests = 0

    def _public(self, url: str) -> bool:
        if self._validate is not None:
            return self._validate(url)
        from core.ai.career_agent import public_url
        return public_url(url)

    def _session(self) -> httpx.Client:
        with self._lock:
            if self._client is None:
                self._client = httpx.Client(
                    timeout=self.timeout, follow_redirects=False,
                    limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
                    headers={"User-Agent": self.user_agent,
                             "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5"})
            return self._client

    def _pace(self, url: str, cancelled: Callable[[], bool]):
        host = (urlsplit(url).hostname or "").lower()
        if not host or self.min_interval <= 0:
            return
        with self._lock:
            slot = max(time.monotonic(), self._next.get(host, 0.0))
            self._next[host] = slot + self.min_interval
        while not cancelled() and time.monotonic() < slot:
            time.sleep(min(0.1, max(0.0, slot - time.monotonic())))

    def fetch(self, url: str, cancelled: Optional[Callable[[], bool]] = None, retries: int = 1) -> FetchResult:
        cancelled = cancelled or (lambda: False)
        started = time.monotonic()
        current = url
        attempt = 0
        hops = 0
        while True:
            if cancelled():
                return FetchResult(url, error="cancelled", elapsed=time.monotonic() - started)
            if not self._public(current):   # every hop, including redirect targets
                return FetchResult(current, error="blocked: not a public HTTP(S) URL", elapsed=time.monotonic() - started)
            self._pace(current, cancelled)
            try:
                self.requests += 1
                with self._session().stream("GET", current) as response:
                    if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("location"):
                        hops += 1
                        if hops > MAX_REDIRECTS:
                            return FetchResult(current, status=response.status_code, error="too many redirects",
                                               elapsed=time.monotonic() - started)
                        current = urljoin(current, response.headers["location"])
                        continue
                    if response.status_code in RETRY_STATUS and attempt < retries:
                        attempt += 1
                        continue
                    if response.status_code != 200:
                        return FetchResult(current, status=response.status_code,
                                           error=f"HTTP {response.status_code}", elapsed=time.monotonic() - started)
                    content_type = response.headers.get("content-type", "").lower()
                    if content_type and "html" not in content_type and "xml" not in content_type:
                        return FetchResult(current, status=200, error=f"not HTML ({content_type[:40]})",
                                           elapsed=time.monotonic() - started)
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_BYTES:
                            return FetchResult(current, status=200, error="response too large",
                                               elapsed=time.monotonic() - started)
                        if cancelled():
                            return FetchResult(current, error="cancelled", elapsed=time.monotonic() - started)
                    declared = response.charset_encoding
                    return FetchResult(current, html=decode_html(bytes(body), declared), status=200,
                                       elapsed=time.monotonic() - started)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt < retries:
                    attempt += 1
                    continue
                return FetchResult(current, error=type(exc).__name__, elapsed=time.monotonic() - started)
            except Exception as exc:   # malformed URL, decoding problems, etc.
                return FetchResult(current, error=type(exc).__name__, elapsed=time.monotonic() - started)

    def close(self):
        with self._lock:
            if self._client is not None:
                self._client.close()
                self._client = None
