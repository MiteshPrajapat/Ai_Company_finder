"""Opt-in real Chrome test against two local, controlled HTTP sites."""

import json
import os
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import pytest
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service

from browser.browser_manager import BrowserManager
from core.ai import career_agent
from core.ai.career_agent import CareerAgent
from core.job_matcher import JobMatcher
from scrapers.careers import CareersScraper


@pytest.mark.skipif(os.getenv("RUN_BROWSER_INTEGRATION") != "1", reason="requires local Chrome")
def test_real_browser_nested_external_portal(monkeypatch):
    class Site(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/":
                body = '<a href="/careers">Careers</a>'
            elif path == "/careers":
                body = '<a href="/opportunities">Explore Opportunities</a>'
            elif path == "/opportunities":
                body = f'<a href="http://127.0.0.1:{portal.server_port}/start">External Job Portal</a>'
            elif path == "/start":
                body = '<a href="/search">Search Jobs</a>'
            elif path == "/search":
                body = '<form action="/results"><input name="q" placeholder="Search title"></form>'
            elif path == "/results":
                body = '<div class="job-card"><a href="/detail1">Python Developer</a></div><a href="/page2">Next Page</a>'
            elif path == "/page2":
                body = '<div class="job-card"><a href="/detail2">Python Engineer</a></div>'
            elif path == "/detail2":
                body = '<h1>Python Engineer</h1><p>Build Python APIs and data systems.</p>'
            else:
                body = '<h1>Python Developer</h1>'
            payload = f"<html><body>{body}</body></html>".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    class Decisions:
        def bind_tools(self, tools, tool_choice=None):
            return self

        def invoke(self, prompt):
            page = json.loads(prompt[prompt.index('{"page":'):])["page"]
            path = page["url"].split("?")[0].rsplit("/", 1)[-1]
            labels = {"": "Careers", "careers": "Explore Opportunities",
                      "opportunities": "External Job Portal", "start": "Search Jobs",
                      "results": "Next Page", "page2": "Python Engineer"}
            if path == "search":
                search = next(item for item in page["elements"] if item["type"] == "input")
                action = {"action": "type", "element_id": search["element_id"], "text": "Python Developer"}
            elif path in labels:
                link = next(item for item in page["elements"] if item["text"] == labels[path])
                action = {"action": "click", "element_id": link["element_id"]}
            else:
                action = {"action": "stop"}
            return SimpleNamespace(tool_calls=[{"args": action}])

    cached = sorted((Path.home() / ".cache" / "selenium" / "chromedriver" / "win64").glob("*/chromedriver.exe"))
    if not cached:
        pytest.skip("No cached ChromeDriver is available")
    homepage = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    portal = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    servers = [homepage, portal]
    threads = [Thread(target=server.serve_forever, daemon=True) for server in servers]
    for thread in threads:
        thread.start()
    monkeypatch.setattr(career_agent, "public_url", lambda url: url.startswith("http://127.0.0.1:"))
    # The fixtures are served from loopback, which the in-browser network guard blocks by design.
    from config.settings import settings
    monkeypatch.setattr(settings.get_config(), "ai_browser_network_guard", False)
    browser = BrowserManager(headless=True, timeout=10)
    def create_cached_driver():
        options = Options()
        options.add_argument("--headless=new")
        options.add_argument("--no-sandbox")
        driver = webdriver.Chrome(service=Service(str(cached[-1])), options=options)
        driver.set_page_load_timeout(10)
        return driver

    monkeypatch.setattr(browser, "_create_driver", create_cached_driver)
    try:
        baseline_start = time.perf_counter()
        baseline = CareersScraper().extract_jobs(
            f"http://127.0.0.1:{homepage.server_port}/", 0,
            JobMatcher(profession="Python Developer"),
            html_content='<html><a href="/careers">Careers</a></html>',
        )
        baseline_seconds = round(time.perf_counter() - baseline_start, 3)
        result = CareerAgent(browser, Decisions(), max_steps=9).run(
            f"http://127.0.0.1:{homepage.server_port}/", "Example", "Python Developer")
        print({"baseline_jobs": len(baseline), "baseline_seconds": baseline_seconds,
               "agent_metrics": result["metrics"]})
        assert {job.title for job in result["jobs"]} == {"Python Developer", "Python Engineer"}
        assert result["metrics"]["pages_visited"] >= 8
        assert result["portal_url"] == f"http://127.0.0.1:{portal.server_port}/start"
        deterministic_start = time.perf_counter()
        deterministic = CareerAgent(browser, None, max_steps=9, deterministic=True).run(
            f"http://127.0.0.1:{homepage.server_port}/", "Example", "Python Developer")
        print({"deterministic_seconds": round(time.perf_counter() - deterministic_start, 3),
               "deterministic_metrics": deterministic["metrics"]})
        assert {job.title for job in deterministic["jobs"]} == {"Python Developer", "Python Engineer"}
        assert deterministic["metrics"]["ai_calls"] == 0
        if os.getenv("RUN_OPENROUTER_LIVE") == "1":
            # Real configured model, real Chrome, controlled sites; model decisions only.
            model = career_agent.configured_model()
            if model is not None:
                live_start = time.perf_counter()
                live = CareerAgent(browser, model, max_steps=9, max_calls=8).run(
                    f"http://127.0.0.1:{homepage.server_port}/", "Example", "Python Developer")
                print({"live_model_seconds": round(time.perf_counter() - live_start, 3),
                       "live_model_stop": live.get("stop_reason"), "live_model_metrics": live["metrics"],
                       "live_model_jobs": sorted(job.title for job in live["jobs"])})
                assert live["jobs"], live.get("stop_reason")
    finally:
        browser.close()
        for server in servers:
            server.shutdown()
            server.server_close()


INTERACTIVE_SCRIPT = """
<style>.tab-pane{display:none}.tab-pane.active{display:block}.collapse{display:none}.collapse.show{display:block}</style>
<script>
document.addEventListener('click', function (event) {
  var control = event.target.closest('[data-toggle]');
  if (!control) { return; }
  var kind = control.getAttribute('data-toggle');
  var ref = control.getAttribute('data-target') || control.getAttribute('href') || '';
  if (ref.charAt(0) !== '#') { return; }
  var panel = document.getElementById(ref.slice(1));
  if (!panel || event.target.closest('a[target=_blank]')) { return; }
  event.preventDefault();
  function fill() {                       // content arrives from the server after the click
    if (panel.getAttribute('data-loaded') || panel.children.length) { return; }
    panel.setAttribute('data-loaded', '1');
    fetch('/fragment/' + panel.id).then(function (r) { return r.text(); })
      .then(function (html) { if (html) { panel.innerHTML = html; } });
  }
  if (kind === 'pill' || kind === 'tab') {
    Array.prototype.forEach.call(panel.parentNode.children, function (pane) { pane.classList.remove('active', 'show'); });
    panel.classList.add('active', 'show');
    var list = control.closest('[role=tablist], ul');
    if (list) { Array.prototype.forEach.call(list.querySelectorAll('[data-toggle]'), function (other) {
      other.classList.remove('active'); other.setAttribute('aria-selected', 'false'); }); }
    control.classList.add('active'); control.setAttribute('aria-selected', 'true');
    fill();
  } else if (kind === 'collapse') {
    var open = panel.classList.toggle('show');
    control.setAttribute('aria-expanded', open ? 'true' : 'false');
    fill();
  }
});
</script>
"""


@pytest.mark.skipif(os.getenv("RUN_BROWSER_INTEGRATION") != "1", reason="requires local Chrome")
def test_real_browser_tabs_and_accordions_on_one_url(monkeypatch):
    """Real Chrome: tab and accordion content that only exists after a real click, on one URL."""
    from retrieval_fakes import accordion_page, fixture, make_lazy
    from selenium.webdriver.common.by import By

    tab_html, tab_lazy = make_lazy(fixture("tabbed_careers.html"), ["pills-profile"])
    pane, panels = make_lazy(f'<div>{tab_lazy["pills-profile"]}</div>',
                             ["robotics-developer", "web-designer", "php-dev", "hr-executive"])
    acc_html, acc_lazy = make_lazy(accordion_page(), ["collapseFour", "collapseFive", "collapseSix"])
    fragments = {"pills-profile": pane, **panels, **acc_lazy}
    pages = {"/tabs": tab_html.replace("</body>", INTERACTIVE_SCRIPT + "</body>"),
             "/accordion": acc_html.replace("</body>", INTERACTIVE_SCRIPT + "</body>")}
    requests = []

    class Site(BaseHTTPRequestHandler):
        def _send(self, body, status=200):
            payload = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            path = self.path.split("?")[0]
            requests.append(("GET", path))
            if path.startswith("/fragment/"):
                time.sleep(0.15)   # the content arrives after the click handler returned
                return self._send(fragments.get(path.rsplit("/", 1)[-1], ""))
            self._send(pages.get(path, "<html><body><p>Not found</p></body></html>"), 200 if path in pages else 404)

        def do_POST(self):
            requests.append(("POST", self.path))
            self._send("<p>received</p>")

        def log_message(self, *args):
            pass

    cached = sorted((Path.home() / ".cache" / "selenium" / "chromedriver" / "win64").glob("*/chromedriver.exe"))
    if not cached:
        pytest.skip("No cached ChromeDriver is available")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(career_agent, "public_url", lambda url: url.startswith("http://127.0.0.1:"))
    from config.settings import settings
    monkeypatch.setattr(settings.get_config(), "ai_browser_network_guard", False)
    browser = BrowserManager(headless=True, timeout=10)

    def create_cached_driver():
        options = Options()
        options.add_argument("--headless=new")
        options.add_argument("--no-sandbox")
        driver = webdriver.Chrome(service=Service(str(cached[-1])), options=options)
        driver.set_page_load_timeout(10)
        return driver

    monkeypatch.setattr(browser, "_create_driver", create_cached_driver)
    try:
        # 1. Loading a tab's href is not a click: the pane stays inactive and nothing is requested.
        browser.navigate(f"{base}/tabs", wait_seconds=0.3)
        driver = browser.get_driver()
        tab = driver.find_element(By.ID, "pills-profile-tab")
        href = tab.get_attribute("href")
        assert href == f"{base}/tabs#pills-profile"                 # Selenium reports the resolved URL
        driver.get(href)
        time.sleep(0.5)
        assert not driver.find_element(By.ID, "pills-profile").is_displayed()
        assert ("GET", "/fragment/pills-profile") not in requests

        # 2. The agent clicks the tab, then expands each vacancy, without a model.
        started = time.perf_counter()
        result = CareerAgent(browser, None, max_steps=30, deterministic=True).run(f"{base}/tabs", "Bluepeak", "All")
        print({"tabs_seconds": round(time.perf_counter() - started, 2), "tabs_metrics": result["metrics"],
               "stop": result["stop_reason"]})
        jobs = {job.title: job for job in result["jobs"]}
        assert sorted(jobs) == ["HR Executive", "PHP Developer", "Robotics Developer", "Web Designer"]
        assert len(result["jobs"]) == 4                     # header-only and detailed sightings are one vacancy
        assert result["metrics"]["tabs_activated"] == 1 and result["metrics"]["accordions_expanded"] == 4
        assert result["metrics"]["ai_calls"] == 0 and jobs["Robotics Developer"].location == "Jaipur"
        assert set(result["visited_urls"]) == {f"{base}/tabs"} and len(driver.window_handles) == 1

        # 3. Accordion page with a large menu: every collapsed vacancy is opened, no form is touched.
        started = time.perf_counter()
        result = CareerAgent(browser, None, max_steps=30, deterministic=True).run(f"{base}/accordion", "Northwind", "All")
        print({"accordion_seconds": round(time.perf_counter() - started, 2), "accordion_metrics": result["metrics"],
               "stop": result["stop_reason"]})
        assert sorted(job.title for job in result["jobs"]) == [
            "Business Analyst", "JAVA Developer", "Sales & Marketing Executive", "Unity game Developer"]
        assert result["metrics"]["accordions_expanded"] == 3 and result["metrics"]["ai_calls"] == 0
        assert not [entry for entry in requests if entry[0] == "POST"]
        assert not [path for _method, path in requests if "hire-" in path or "connectemail" in path]
    finally:
        browser.close()
        server.shutdown()
        server.server_close()
