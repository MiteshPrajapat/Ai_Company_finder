"""Bounded, career-focused link crawler (retrieval level 5).

A prioritized frontier over same-site links that look career related. Depth,
page count, repeated URLs and repeated content are all bounded; unrelated
sections (blog, products, services, legal) are never followed.
"""

from __future__ import annotations

import heapq
import re
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Callable, Optional
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from notifications.identity import canonical_url

STRONG = re.compile(r"current\s+openings?|open\s+positions?|job\s+openings?|view\s+(?:all\s+)?(?:jobs|openings|positions)|"
                    r"vacanc(?:y|ies)|we(?:'|’)?re\s+hiring|all\s+jobs|job\s+(?:listings?|board|details?)", re.I)
RELATED = re.compile(r"career|job|hiring|recruit|opening|vacanc|intern|work[-\s]?with[-\s]?us|join[-\s]?(?:us|our)|"
                     r"opportunit|position", re.I)
SKIP = re.compile(r"blog|news|press|product|service|solution|portfolio|case-?stud|privacy|terms|"
                  r"login|log-?in|sign-?(?:in|up)|register|apply|cart|checkout|hire-|/hire|"
                  r"\.(?:pdf|jpe?g|png|gif|svg|zip|docx?|xlsx?|mp4|exe)(?:$|\?)", re.I)


@dataclass
class CrawlResult:
    pages: list = field(default_factory=list)        # [(url, html)] in fetch order
    external_portals: list = field(default_factory=list)
    fetched: int = 0
    skipped_duplicates: int = 0
    stop_reason: str = "frontier exhausted"


def score_link(text: str, href: str) -> int:
    """0 = do not follow. Anchor text outranks URL shape; unrelated sections are excluded."""
    path = urlsplit(href).path.lower()
    label = " ".join((text or "").split())
    if SKIP.search(path) or (SKIP.search(label) and not STRONG.search(label)):
        return 0
    score = 0
    if STRONG.search(label):
        score += 5
    elif RELATED.search(label):
        score += 3
    if STRONG.search(path.replace("-", " ").replace("_", " ")):
        score += 3
    elif RELATED.search(path):
        score += 2
    return score


def career_links(html: str, base_url: str) -> tuple[list, list]:
    """(same-site career links as (score, url), external links that look like recruitment portals)."""
    from scrapers.ats_feeds import detect_platform
    soup = BeautifulSoup(html or "", "html.parser")
    host = (urlsplit(base_url).hostname or "").lower().removeprefix("www.")
    internal: dict[str, int] = {}
    external: list[str] = []
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        target = canonical_url(urljoin(base_url, href))
        if not target or target == canonical_url(base_url):
            continue
        target_host = (urlsplit(target).hostname or "").lower().removeprefix("www.")
        text = anchor.get_text(" ", strip=True)
        if target_host != host:
            if detect_platform(target)[0] != "custom" and target not in external:
                external.append(target)
            continue
        score = score_link(text, target)
        if score:
            internal[target] = max(score, internal.get(target, 0))
    return sorted(((score, url) for url, score in internal.items()), reverse=True), external


def crawl(fetcher, start_pages: list, max_depth: int = 3, max_pages: int = 20,
          cancelled: Optional[Callable[[], bool]] = None, visited: Optional[set] = None) -> CrawlResult:
    """Fetch career-related pages reachable from ``start_pages`` ([(url, html)]), best links first."""
    cancelled = cancelled or (lambda: False)
    result = CrawlResult()
    seen_urls = set(visited or set()) | {canonical_url(url) for url, _ in start_pages}
    seen_content: set[str] = set()
    frontier: list = []
    order = 0

    def enqueue(html: str, base: str, depth: int):
        nonlocal order
        links, external = career_links(html, base)
        for portal in external:
            if portal not in result.external_portals:
                result.external_portals.append(portal)
        if depth > max_depth:
            return
        for score, url in links:
            if url not in seen_urls:
                seen_urls.add(url)
                order += 1
                heapq.heappush(frontier, (-score, depth, order, url))

    for url, html in start_pages:
        if html:
            seen_content.add(sha256(BeautifulSoup(html, "html.parser").get_text(" ", strip=True).encode()).hexdigest())
            enqueue(html, url, 1)
    while frontier:
        if cancelled():
            result.stop_reason = "cancelled"
            break
        if result.fetched >= max_pages:
            result.stop_reason = "page limit reached"
            break
        _score, depth, _order, url = heapq.heappop(frontier)
        page = fetcher.fetch(url, cancelled)
        result.fetched += 1
        if not page.ok:
            continue
        fingerprint = sha256(BeautifulSoup(page.html, "html.parser").get_text(" ", strip=True).encode()).hexdigest()
        if fingerprint in seen_content:
            result.skipped_duplicates += 1
            continue
        seen_content.add(fingerprint)
        result.pages.append((page.url or url, page.html))
        enqueue(page.html, page.url or url, depth + 1)
    return result
