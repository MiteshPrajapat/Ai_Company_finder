"""Test doubles for the retrieval engine tests: a stateful browser and an offline fetcher.

``LiveDriver`` keeps one mutable DOM per loaded page and reproduces the browser behaviour
that the career-portal bugs depended on:

* ``get_attribute("href")`` returns the resolved absolute URL (as Selenium does), so
  ``href="#pane"`` is reported as ``<page>#pane``;
* ``driver.get()`` on the current page with another fragment changes only the URL: no
  click handler runs, so no tab is activated;
* ``element.click()`` runs Bootstrap-like tab / pill / collapse / ``<details>`` handlers,
  optionally loading content that is not in the document before the click;
* elements inside inactive tab panes and collapsed panels are not displayed.
"""

from pathlib import Path
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from selenium.webdriver.common.by import By

from core.retrieval.http_fetcher import FetchResult

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def accordion_page(menu_links: int = 90) -> str:
    """The accordion fixture with a large services menu (more links than the agent's element cap)."""
    menu = "".join(f'<a href="/hire-stack{i}-developers.html">Hire Stack{i} Developers</a>' for i in range(menu_links))
    return fixture("accordion_careers.html").replace("<!--MEGAMENU-->", menu)


def make_lazy(html: str, ids) -> tuple[str, dict]:
    """Move the content of the given element ids out of the document (loaded on first click)."""
    soup = BeautifulSoup(html, "html.parser")
    lazy = {}
    for element_id in ids:
        node = soup.find(id=element_id)
        lazy[element_id] = node.decode_contents()
        node.clear()
    return str(soup), lazy


def _shown(tag) -> bool:
    node, child = tag, None
    while node is not None and getattr(node, "name", None):
        classes = node.get("class") or []
        if ("tab-pane" in classes and "active" not in classes) or ("collapse" in classes and "show" not in classes):
            return False
        if node.has_attr("hidden") or "display:none" in (node.get("style") or "").replace(" ", ""):
            return False
        if node.name == "details" and not node.has_attr("open") and child is not None and child.name != "summary":
            return False
        child, node = node, node.parent
    return True


class LiveElement:
    def __init__(self, driver, tag):
        self.driver, self.tag = driver, tag
        self.id = id(tag)
        self.tag_name = tag.name

    @property
    def text(self):
        return self.tag.get_text(" ", strip=True) if _shown(self.tag) else ""

    def get_attribute(self, name):
        if name == "outerHTML":
            return str(self.tag)
        value = self.tag.get(name)
        if isinstance(value, list):
            value = " ".join(value)
        if name == "type" and value is None and self.tag.name == "button":
            return "submit"                                   # the DOM property default, as Selenium reports it
        if name == "href" and value is not None and self.tag.name == "a" and not value.startswith("javascript:"):
            return urljoin(self.driver.current_url, value)   # Selenium resolves href
        return value

    def is_displayed(self):
        return _shown(self.tag)

    def is_enabled(self):
        return not self.tag.has_attr("disabled")

    def click(self):
        self.driver.click(self.tag)

    def clear(self):
        pass

    def send_keys(self, *args):
        self.driver.typed.append((self.tag.get("name"), args[0]))

    def find_elements(self, by, selector):
        if by == By.XPATH:
            parent = self.tag.find_parent("form") if selector == "ancestor::form" else None
            return [LiveElement(self.driver, parent)] if parent is not None else []
        found = self.tag.find_all(selector) if by == By.TAG_NAME else self.tag.select(selector)
        return [LiveElement(self.driver, tag) for tag in found]


class LiveDriver:
    def __init__(self, pages, lazy=None, hash_tabs=False, dead=(), popups=()):
        self.pages, self.lazy = pages, dict(lazy or {})
        self.hash_tabs, self.dead, self.popups = hash_tabs, set(dead), set(popups)
        self.window_handles = ["main"]
        self.current_url = "about:blank"
        self.dom = BeautifulSoup("", "html.parser")
        self.pending = {}
        self.gets, self.clicks, self.submitted, self.typed, self.scripts, self.handlers = [], [], [], [], [], []

    # ------------------------------------------------------------------ navigation
    def get(self, url):
        self.gets.append(url)
        same_document = url.split("#")[0] == self.current_url.split("#")[0] and url != self.current_url
        self.current_url = url
        if not same_document:   # a fragment-only change keeps the document and runs no handler
            page = self.pages.get(url.split("#")[0])
            if page is None:
                page = self.pages.get(url.split("?")[0].split("#")[0], "<p>Not found</p>")
            self.dom = BeautifulSoup(page, "html.parser")
            self.pending = dict(self.lazy)

    @property
    def page_source(self):
        return str(self.dom)

    def find_elements(self, by, selector):
        found = self.dom.find_all(selector) if by == By.TAG_NAME else self.dom.select(selector)
        return [LiveElement(self, tag) for tag in found]

    def execute_script(self, script, *_args):
        self.scripts.append(script)

    def back(self):
        pass

    # ------------------------------------------------------------------ click handlers
    def click(self, tag):
        self.clicks.append(tag.get_text(" ", strip=True)[:60])
        node = tag
        while node is not None and getattr(node, "name", None):   # the event bubbles to the nearest control
            if self._activate(node):
                return
            node = node.parent

    def _load(self, panel, target):
        if panel is not None and target in self.pending:
            panel.append(BeautifulSoup(self.pending.pop(target), "html.parser"))

    @staticmethod
    def _drop(node, *names):
        node["class"] = [name for name in node.get("class", []) if name not in names]

    def _activate(self, node) -> bool:
        toggle = (node.get("data-bs-toggle") or node.get("data-toggle") or "").lower()
        href = node.get("href") or ""
        target = (node.get("data-bs-target") or node.get("data-target") or (href if href.startswith("#") else "")
                  or node.get("aria-controls") or "").lstrip("#")
        label = node.get_text(" ", strip=True)
        is_tab = toggle in ("tab", "pill") or node.get("role") == "tab"
        is_collapse = toggle == "collapse" or (node.get("aria-expanded") is not None and target)
        if (is_tab or is_collapse) and label in self.dead:
            return True   # the handler runs and changes nothing
        if label in self.popups:
            self.window_handles.append("popup")
            return True
        if is_tab:
            pane = self.dom.find(id=target) if target else None
            self._load(pane, target)
            if pane is not None:
                for sibling in pane.parent.find_all(class_="tab-pane", recursive=False):
                    self._drop(sibling, "active", "show")
                pane["class"] = [*pane.get("class", []), "active", "show"]
            tablist = node.find_parent(attrs={"role": "tablist"}) or node.find_parent("ul")
            for other in (tablist.select("[data-toggle], [data-bs-toggle], [role='tab']") if tablist else []):
                self._drop(other, "active")
                other["aria-selected"] = "false"
            node["class"] = [*node.get("class", []), "active"]
            node["aria-selected"] = "true"
            if self.hash_tabs and target:
                self.current_url = self.current_url.split("#")[0] + "#" + target
            return True
        if is_collapse:
            panel = self.dom.find(id=target)
            self._load(panel, target)
            if panel is not None:
                opened = "show" in panel.get("class", [])
                group = node.get("data-parent") or panel.get("data-parent")
                for other in (self.dom.select(f"{group} .collapse") if group else []):
                    self._drop(other, "show")
                self._drop(panel, "show")
                if not opened:
                    panel["class"] = [*panel.get("class", []), "show"]
                for trigger in self.dom.select("[data-toggle='collapse'], [data-bs-toggle='collapse']"):
                    ref = (trigger.get("data-bs-target") or trigger.get("data-target") or trigger.get("href") or "")
                    other = self.dom.find(id=ref.lstrip("#")) if ref.startswith("#") else None
                    if other is not None:
                        trigger["aria-expanded"] = "true" if "show" in other.get("class", []) else "false"
            return True
        if node.name == "summary":
            details = node.parent
            if details.has_attr("open"):
                del details["open"]
            else:
                details["open"] = ""
            return True
        if node.name == "a" and href and not href.startswith(("#", "javascript:")):
            self.get(urljoin(self.current_url, href))
            return True
        if node.name in ("button", "input") and (node.get("type") in ("submit", "button") or node.find_parent("form")):
            self.submitted.append(label or node.get("name") or "")
            return True
        if node.name == "a":
            self.handlers.append(label)   # a javascript: link ran its handler (chat widget, popup, ...)
            return True
        return False


class LiveBrowser:
    def __init__(self, pages, **options):
        self.driver = LiveDriver(pages, **options)
        self.closed = 0

    def navigate(self, url, wait_seconds=0):
        self.driver.get(url)
        return self.driver.page_source

    def get_current_url(self):
        return self.driver.current_url

    def get_driver(self):
        return self.driver

    def close(self):
        self.closed += 1


class FakeFetcher:
    """Offline HttpFetcher stand-in: serves a dict of pages and records every request."""

    def __init__(self, pages):
        self.pages = pages
        self.requests = 0
        self.urls = []

    def fetch(self, url, cancelled=None, retries=1):
        if cancelled and cancelled():
            return FetchResult(url, error="cancelled")
        self.requests += 1
        self.urls.append(url)
        page = self.pages.get(url.split("#")[0])
        return FetchResult(url, html=page, status=200) if page else FetchResult(url, status=404, error="HTTP 404")

    def close(self):
        pass
