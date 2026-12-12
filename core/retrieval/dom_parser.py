"""Complete-DOM vacancy extraction (retrieval level 4).

Reads the whole document, not just browser-visible text, so vacancies inside
inactive tabs, collapsed accordions, expandable cards, ``<details>``, modals,
tables and plain heading runs are found without any browser interaction or
model call. Each vacancy keeps its own title/description/fields: nothing is
flattened across jobs.

Hidden content is only trusted when a discoverable control (tab, collapse
trigger, ``<details>``, modal trigger) owns it; orphan hidden blocks,
templates, navigation, forms, footers and testimonials are ignored.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, NavigableString, Tag

HEADINGS = ["h1", "h2", "h3", "h4", "h5", "h6"]
ROLE = re.compile(
    r"\b(?:developer|engineer|programmer|designer|analyst|executive|manager|architect|tester|intern|trainee|"
    r"consultant|specialist|administrator|officer|lead|associate|assistant|writer|marketer|recruiter|"
    r"accountant|scientist|researcher|technician|coordinator|strategist|animator|editor|artist|devops|sde|"
    r"qa|seo|hr|bde|director|supervisor|operator|trainer|teacher|telecaller|receptionist|representative|"
    r"advisor|counsell?or|fresher)s?\b", re.I)
NOT_TITLE = re.compile(
    r"^(?:(?:job|role|position)\s+)?(?:summary|descriptions?|overview|details?|profile|purpose)$|"
    r"responsibilit|requirements?$|qualifications?|"
    r"^(?:required\s+|key\s+|technical\s+|tech\s+)?skills?(?:\s+required)?$|"
    r"^(?:eligibility|benefits|perks.*|education|experience|location|salary|compensation|introduction)$|"
    r"^(?:what|who|why|how|when|where|which|can|do|does|is|are|will|our|your|meet|life|join|welcome|build|"
    r"grow|explore|discover|start|about|contact|apply|hire|hiring|view|see|read|learn|send|submit|upload|"
    r"fill|for|top|best)\b|"
    r"^(?:current|open|job|latest|new)\s+(?:openings?|positions?|vacanc\w+|jobs?|opportunit\w+)$|"
    r"^(?:careers?|jobs?|vacanc(?:y|ies)|internships?|openings?|opportunities)$|"
    r"we(?:['’]?re|\s+are)\s+hiring|[?!@]|https?://", re.I)
MARKERS = {
    "experience": re.compile(r"\d\s*(?:\+|-|–|—|to)?\s*\d*\+?\s*(?:years?|yrs?)\b|\bfreshers?\b|"
                             r"\bexp(?:erience)?\.?\s*[:\-–]", re.I),
    "skills": re.compile(r"\bskills?\b|\bproficien\w+|\bknowledge\s+of\b|\bhands-on\b|\bfamiliarity\b", re.I),
    "duties": re.compile(r"\bresponsibilit\w+|\bduties\b|\bjob\s+(?:description|summary|profile)\b", re.I),
    "requirements": re.compile(r"\brequirements?\b|\bqualifications?\b|\beligibility\b|\bbachelor|\bdegree\b|"
                               r"\bb\.?\s?tech\b|\bgraduate\b", re.I),
    "pay": re.compile(r"₹|\brs\.?\s*\d|\binr\b|\blpa\b|\bctc\b|\bsalary\b|\bstipend\b|\$\s*\d", re.I),
    "vacancy": re.compile(r"\b\d+\s+(?:vacanc\w+|openings?|positions?|posts?)\b|\bfull[- ]?time\b|"
                          r"\bpart[- ]?time\b|\bcontract\b", re.I),
    "apply": re.compile(r"\bapply\b|\bsend\s+(?:your\s+)?(?:resume|cv)\b", re.I),
}
HIRING = re.compile(r"career|job|hiring|vacanc|opening|position|opportunit|recruit|internship|"
                    r"work\s+with\s+us|join\s+(?:us|our)", re.I)
RELEVANT_TAB = re.compile(r"opening|vacanc|position|\bjobs?\b|career|opportunit|intern|hiring|recruit|"
                          r"join\s+(?:us|our)", re.I)
ZONE = re.compile(r"(?:^|\s)(?:\w*nav(?:bar|igation)?|\w*menu\w*|breadcrumbs?|\w*footer\w*|\w*testimonials?\w*|"
                  r"\w*testi|reviews?|blog\w*|news\w*|cookie\w*|chat\w*|sidebar|marquee)(?:\s|$)", re.I)
ZONE_TAGS = {"nav", "header", "footer", "form", "template", "noscript", "aside", "blockquote", "select"}
HIDDEN_CLASS = {"d-none", "hidden", "hide", "invisible"}
OWNED_CLASS = {"tab-pane", "collapse", "collapsing", "modal", "accordion-collapse", "panel-collapse"}
BADGE = re.compile(r"badge|label|tag|chevron|icon|arrow|count", re.I)
TRAILING_BADGE = re.compile(r"\s*[(\-–|]?\s*\b(?:new|hot|urgent(?:\s+hiring)?|immediate(?:\s+joiners?)?)\b\s*\)?\s*$", re.I)
EMPLOYMENT = re.compile(r"^(?:full[- ]?time|part[- ]?time|contract(?:ual)?|internship|freelance|temporary|permanent)$", re.I)
PAY_VALUE = re.compile(r"(?:₹|\brs\.?|\binr\b|\$|\busd\b)\s*[\d,.]+|\b[\d.]+\s*(?:-|–|to)?\s*[\d.]*\s*lpa\b", re.I)
EXPERIENCE_VALUE = re.compile(r"(?:\d+(?:\.\d+)?\s*(?:\+|(?:-|–|—|to)\s*\d+(?:\.\d+)?\+?)?\s*(?:years?|yrs?|months?)"
                              r"(?:\s+(?:of\s+)?(?:relevant\s+)?exp(?:erience)?)?|\bfreshers?(?:\s+(?:can|may)\s+apply)?)", re.I)
TABLE_TITLE = re.compile(r"position|title|role|designation|opening|\bpost\b|profile|vacancy", re.I)
SEP = " | "


def clean(text: str) -> str:
    return " ".join((text or "").split())


@dataclass
class VacancySection:
    title: str
    description: str = ""
    requirements: str = ""
    experience: Optional[str] = None
    location: Optional[str] = None
    employment_type: Optional[str] = None
    salary: Optional[str] = None
    openings: Optional[str] = None
    department: Optional[str] = None
    job_url: Optional[str] = None       # only a real per-vacancy link; never fabricated
    apply_url: Optional[str] = None
    section_id: str = ""
    container: str = "section"          # accordion | tab | modal | block | heading | table
    hidden: bool = False
    tab: Optional[str] = None


@dataclass
class DomScan:
    sections: list = field(default_factory=list)      # accepted vacancies with their own content
    pending: list = field(default_factory=list)       # controls that must be operated to reveal content
    tabs: list = field(default_factory=list)          # {label,target,active,relevant,chars}
    rejected: list = field(default_factory=list)      # {title,stage,reason}
    counts: dict = field(default_factory=dict)        # tabs / accordions / modals seen in the document
    hiring_context: bool = False


def plausible_title(title: str) -> bool:
    text = clean(title)
    return 3 <= len(text) <= 80 and len(text.split()) <= 8 and not NOT_TITLE.search(text) \
        and not re.fullmatch(r"[\d\W]+", text) and "@" not in text \
        and not re.search(r"email\s*protected|https?://|www\.", text, re.I)   # contact details are not titles


def marker_kinds(text: str) -> set:
    return {name for name, pattern in MARKERS.items() if pattern.search(text or "")}


def _classes(node: Tag) -> str:
    return " ".join([*(node.get("class") or []), node.get("id") or ""]).replace("-", " ").replace("_", " ")


def title_of(node: Tag) -> str:
    """Title text of a header/trigger without badges, icons or nested meta."""
    head = node if node.name in HEADINGS else (
        node.find(HEADINGS) or node.find(class_=re.compile(r"title|heading|designation|job-?name", re.I)) or node)
    parts = []
    for child in head.children:
        if isinstance(child, NavigableString):
            parts.append(str(child))
        elif isinstance(child, Tag) and child.name not in ("i", "svg", "small", "sup", "img") \
                and not BADGE.search(" ".join(child.get("class") or [])):
            parts.append(child.get_text(" "))
    text = clean(" ".join(parts)) or clean(head.get_text(" "))
    return TRAILING_BADGE.sub("", text).strip(" \t-–—+•›»:|")


class _Parser:
    def __init__(self, soup: BeautifulSoup, url: str):
        self.soup, self.url = soup, url
        self.ids = {el["id"]: el for el in soup.find_all(id=True)}
        self.scan = DomScan()
        self.found: dict[str, VacancySection] = {}
        self.owned: set[int] = set()        # hidden containers owned by a discoverable control
        self.pane_label: dict[int, str] = {}
        head = " ".join(filter(None, [urlsplit(url).path, clean(soup.title.get_text()) if soup.title else "",
                                      clean(soup.h1.get_text(" ")) if soup.h1 else ""]))
        self.page_context = bool(HIRING.search(head))
        self.scan.hiring_context = self.page_context

    # ------------------------------------------------------------------ structure helpers
    def kind(self, el: Tag) -> Optional[str]:
        toggle = (el.get("data-bs-toggle") or el.get("data-toggle") or "").lower()
        if toggle in ("tab", "pill", "list") or el.get("role") == "tab":
            return "tab"
        if toggle == "collapse" or el.name == "summary":
            return "accordion"
        if toggle == "modal":
            return "modal"
        if toggle or el.get("aria-haspopup") in ("menu", "true", "listbox"):
            return None
        if el.name in ("input", "select", "textarea"):
            return None
        return "accordion" if el.has_attr("aria-controls") or el.has_attr("aria-expanded") else None

    def target(self, el: Tag) -> Optional[Tag]:
        for name in ("data-bs-target", "data-target", "href", "aria-controls"):
            ref = (el.get(name) or "").strip()
            if name == "href" and "#" not in ref:
                continue
            ref = ref.rsplit("#", 1)[-1]
            if ref and ref in self.ids:
                return self.ids[ref]
        if el.name == "summary" and el.parent is not None and el.parent.name == "details":
            return el.parent
        node = el
        for _ in range(3):   # header wrappers: the panel is the next sibling of the header
            sibling = node.find_next_sibling()
            if sibling is not None and sibling.name not in HEADINGS and len(clean(sibling.get_text(" "))) > 20 \
                    and not sibling.find(attrs={"data-toggle": True}) and not sibling.find(attrs={"data-bs-toggle": True}):
                return sibling
            node = node.parent
            if node is None or node.name in ("body", "html", "[document]"):
                break
        return None

    def excluded(self, node: Tag) -> bool:
        for el in [node, *node.parents]:
            if not isinstance(el, Tag) or el.name in ("body", "html", "[document]"):
                continue
            if el.name in ZONE_TAGS or el.get("role") == "navigation" or ZONE.search(_classes(el)):
                return True
        return False

    def orphan_hidden(self, node: Tag) -> bool:
        """Hidden content nobody can reveal is a template or leftover, not a published vacancy."""
        for el in [node, *node.parents]:
            if not isinstance(el, Tag) or el.name in ("body", "html", "[document]"):
                continue
            classes = set(el.get("class") or [])
            hidden = el.has_attr("hidden") or "display:none" in (el.get("style") or "").replace(" ", "").lower() \
                or classes & HIDDEN_CLASS
            if hidden and id(el) not in self.owned and not classes & OWNED_CLASS \
                    and el.name != "details" and el.get("role") != "tabpanel":
                return True
        return False

    def context(self, node: Tag) -> bool:
        if self.page_context:
            return True
        for depth, el in enumerate([node, *node.parents]):
            if depth > 7 or not isinstance(el, Tag) or el.name in ("body", "html", "[document]"):
                break
            if HIRING.search(self.pane_label.get(id(el), "")):
                return True
            for count, sibling in enumerate(el.find_previous_siblings()):
                if count > 6:
                    break
                head = sibling if sibling.name in HEADINGS else sibling.find(HEADINGS)
                if head is not None and HIRING.search(head.get_text(" ")):
                    return True
        return False

    def tab_of(self, node: Tag) -> Optional[str]:
        for el in [node, *node.parents]:
            if id(el) in self.pane_label:
                return self.pane_label[id(el)]
        return None

    def reject(self, title: str, reason: str):
        if title and len(self.scan.rejected) < 60:
            self.scan.rejected.append({"title": title[:80], "stage": "validation", "reason": reason})

    # ------------------------------------------------------------------ fields
    def fields(self, section: VacancySection, header: Optional[Tag], body: Optional[Tag]):
        strings = []
        for node in (header, body):
            if node is not None:
                strings += [clean(text) for text in node.stripped_strings]
        strings = [text for text in strings if text and text != section.title]
        flat = SEP.join(strings)

        def labelled(pattern: str, limit: int = 60) -> Optional[str]:
            match = re.search(r"(?:" + pattern + r")\s*(?:required)?\s*[:\-–]\s*(?:\|\s*)?([^|]{2," + str(limit) + r"})",
                              flat, re.I)
            return clean(match.group(1)) if match else None

        experience = labelled(r"(?:relevant\s+|work\s+|total\s+|min(?:imum)?\s+)?exp(?:erience)?\.?")
        if not experience:
            match = EXPERIENCE_VALUE.search(flat[:600])
            experience = clean(match.group(0)) if match else None
        section.experience = experience[:120] if experience else None
        section.location = labelled(r"(?:job\s+)?location|place\s+of\s+work")
        section.employment_type = labelled(r"(?:job|employment)\s+type")
        section.salary = labelled(r"salary|ctc|stipend|package|compensation")
        openings = re.search(r"\b(\d+)\s+(?:vacanc\w+|openings?|positions?|posts?)\b", flat, re.I)
        section.openings = openings.group(0) if openings else None
        for node in (header, body):
            if node is None:
                continue
            for leaf in node.find_all(["span", "li", "p", "small", "td", "div"], limit=60):
                if leaf.find(["div", "p", "ul", "table", "span", "li"]):
                    continue
                text = clean(leaf.get_text(" "))
                if not text or len(text) > 60:
                    continue
                icon = " ".join(" ".join(i.get("class") or []) for i in leaf.find_all(["i", "svg"]))
                if not section.location and re.search(r"map|location|pin|geo", icon + " " + _classes(leaf), re.I):
                    section.location = text
                elif not section.employment_type and EMPLOYMENT.match(text):
                    section.employment_type = text
                elif not section.salary and PAY_VALUE.search(text) and re.search(r"month|annum|year|lpa|pa\b|/", text, re.I):
                    section.salary = text
        if body is not None:
            lines = [clean(text) for text in body.stripped_strings if clean(text)]
            section.description = " ".join(lines)[:1500]
            requirements, collecting = [], False
            for line in lines:
                label = line.rstrip(":").strip()
                if re.fullmatch(r"(?:requirements?|(?:required\s+|key\s+)?skills?(?:\s+required)?|qualifications?|"
                                r"eligibility)", label, re.I):
                    collecting = True
                elif collecting and len(label.split()) <= 4 and NOT_TITLE.search(label):
                    collecting = False
                elif collecting:
                    requirements.append(line)
            section.requirements = "; ".join(requirements)[:800]
            for link in body.find_all("a", href=True):
                if re.search(r"\bapply\b", link.get_text(" "), re.I):
                    target = urljoin(self.url, link["href"])
                    if target.startswith(("http://", "https://")) and "email-protection" not in target:
                        section.apply_url = target
                        break
        if header is not None and not section.apply_url:
            link = header.find("a", href=True, string=re.compile(r"apply", re.I)) or next(
                (a for a in header.find_all("a", href=True) if re.search(r"\bapply\b", a.get_text(" "), re.I)), None)
            if link is not None and urljoin(self.url, link["href"]).startswith(("http://", "https://")):
                section.apply_url = urljoin(self.url, link["href"])

    def add(self, section: VacancySection):
        key = section.title.casefold()
        existing = self.found.get(key)
        if existing is None:
            self.found[key] = section
            return
        for name in ("description", "requirements", "experience", "location", "employment_type", "salary",
                     "openings", "department", "job_url", "apply_url", "section_id", "tab"):
            new, old = getattr(section, name), getattr(existing, name)
            if new and (not old or (name == "description" and len(new) > len(old))):
                setattr(existing, name, new)
        existing.hidden = existing.hidden or section.hidden
        if existing.container in ("block", "heading") and section.container not in ("block", "heading"):
            existing.container = section.container

    # ------------------------------------------------------------------ detectors
    def tabs(self):
        for trigger in self.soup.select("[role='tab'], [data-toggle='tab'], [data-toggle='pill'], "
                                        "[data-bs-toggle='tab'], [data-bs-toggle='pill']"):
            label = clean(trigger.get_text(" "))[:80]
            pane = self.target(trigger) if (trigger.get("href") or trigger.get("data-target") or
                                            trigger.get("data-bs-target") or trigger.get("aria-controls")) else None
            if not label or any(tab["label"] == label and tab["target"] == (pane.get("id") if pane else "")
                                for tab in self.scan.tabs):
                continue
            holder = trigger.parent if trigger.parent is not None and trigger.parent.name == "li" else None
            classes = set(trigger.get("class") or []) | set((holder.get("class") or []) if holder else [])
            active = trigger.get("aria-selected") == "true" or "active" in classes
            if pane is not None:
                self.owned.add(id(pane))
                self.pane_label.setdefault(id(pane), label)
            chars = len(clean(pane.get_text(" "))) if pane is not None else 0
            relevant = bool(RELEVANT_TAB.search(label)) and not re.search(r"process|apply|form", label, re.I) \
                and not (pane is not None and pane.find("form"))
            self.scan.tabs.append({"label": label, "target": pane.get("id", "") if pane is not None else "",
                                   "active": active, "relevant": relevant, "chars": chars})
            if relevant and not active and chars < 60:
                self.scan.pending.append({"kind": "tab", "label": label,
                                          "target": pane.get("id", "") if pane is not None else ""})

    def controls(self):
        """Collapse triggers, <details> and modal triggers: title on the control, content in its panel."""
        seen_panels: set[int] = set()
        triggers = [el for el in self.soup.select("[data-toggle], [data-bs-toggle], [aria-controls], "
                                                  "[aria-expanded], summary") if self.kind(el) in ("accordion", "modal")]
        counts = {"accordion": 0, "modal": 0}
        entries = []
        for trigger in triggers:
            panel = self.target(trigger)
            if panel is not None:
                self.owned.add(id(panel))
            entries.append((trigger, panel))
        for trigger, panel in entries:
            kind = self.kind(trigger)
            if self.excluded(trigger) or (panel is not None and (id(panel) in seen_panels or panel.find("form")
                                                                  or panel.name == "form")):
                continue
            if self.orphan_hidden(trigger):
                continue
            counts[kind] += 1
            title = title_of(trigger)
            if kind == "modal" and not plausible_title(title) and panel is not None:
                title = title_of(panel)
            if not plausible_title(title):
                continue
            body_node = panel
            if panel is not None and panel.name == "details":
                body_text = clean(" ".join(text for text in panel.stripped_strings))
                body_text = body_text.replace(clean(trigger.get_text(" ")), "", 1)
            else:
                body_text = clean(panel.get_text(" ")) if panel is not None else ""
            header_text = clean(trigger.get_text(" ")).replace(title, "", 1)
            nested = [title_of(inner) for inner in (panel.select("[data-toggle], [data-bs-toggle], [aria-controls], "
                                                                 "[aria-expanded], summary") if panel is not None else [])
                      if self.kind(inner) == "accordion" and inner is not trigger]
            if any(plausible_title(name) and ROLE.search(name) for name in nested):
                # A group (e.g. a department) wrapping vacancy accordions: its children are the jobs.
                for inner in panel.find_all(True):
                    inner.attrs.setdefault("data-jf-department", title)
                continue
            role = bool(ROLE.search(title))
            kinds = marker_kinds(body_text + " " + header_text)
            context = self.context(trigger)
            expanded = trigger.get("aria-expanded") == "true" or (
                panel is not None and "show" in (panel.get("class") or [])) or (
                panel is not None and panel.name == "details" and panel.has_attr("open"))
            if not ((role and (kinds or context)) or (len(kinds) >= 2 and context)):
                if context and len(body_text) < 40 and kind == "accordion" and len(self.scan.pending) < 24:
                    # Nothing to judge yet: the content only exists after the control is operated.
                    self.scan.pending.append({"kind": kind, "label": title, "ambiguous": True,
                                              "target": panel.get("id", "") if panel is not None else ""})
                else:
                    self.reject(title, "expandable section without vacancy evidence")
                continue
            if len(body_text) < 40 and not kinds - {"apply"}:
                self.scan.pending.append({"kind": kind, "label": title,
                                          "target": panel.get("id", "") if panel is not None else ""})
                continue
            if panel is not None:
                seen_panels.add(id(panel))
            section = VacancySection(title=title, container=kind, hidden=not expanded,
                                     section_id=(panel.get("id") if panel is not None else "") or "",
                                     tab=self.tab_of(trigger), department=trigger.get("data-jf-department"))
            self.fields(section, trigger, body_node if body_node is not trigger else None)
            self.add(section)
            if panel is not None and len(body_text) < 40 and not expanded and len(self.scan.pending) < 24:
                # The header proves the vacancy; its details only exist after the panel is opened.
                self.scan.pending.append({"kind": kind, "label": title, "details": True,
                                          "target": panel.get("id", "")})
        self.scan.counts = {"tabs": len(self.scan.tabs), "accordions": counts["accordion"], "modals": counts["modal"]}

    def blocks(self):
        """Title-first blocks and flat heading runs, with or without any toggle attributes."""
        nodes = self.soup.find_all(HEADINGS) + self.soup.find_all(
            class_=re.compile(r"(?:job|position|vacancy|opening|role)[-_]?(?:title|name)", re.I))
        for head in nodes:
            title = title_of(head)
            if not plausible_title(title) or not ROLE.search(title):
                continue
            if self.excluded(head) or self.orphan_hidden(head) or head.find_parent("table") is not None:
                continue
            level = int(head.name[1]) if head.name in HEADINGS else 7
            block = head
            while block.parent is not None and block.parent.name not in ("body", "html", "[document]"):
                parent = block.parent
                others = [other for other in parent.find_all(HEADINGS) if other is not head and head not in other.parents
                          and other not in head.descendants and int(other.name[1]) <= level]
                if others or parent.find("form") or len(clean(parent.get_text(" "))) > 5000:
                    break
                block = parent
            if block is head:   # flat run: content is the following siblings up to the next peer heading
                body = BeautifulSoup("<div></div>", "html.parser").div
                for sibling in head.find_next_siblings():
                    if sibling.name in HEADINGS and int(sibling.name[1]) <= level:
                        break
                    body.append(BeautifulSoup(str(sibling), "html.parser"))
                header, container = None, "heading"
            else:
                body, header, container = block, None, "block"
            text = clean(body.get_text(" ")).replace(title, "", 1)
            if len(marker_kinds(text)) < 2 or not self.context(head):
                if title.casefold() not in self.found:
                    self.reject(title, "heading without vacancy details")
                continue
            link = head.find("a", href=True) or (head if head.name == "a" and head.get("href") else None)
            section = VacancySection(title=title, container=container, tab=self.tab_of(head),
                                     hidden=self.tab_of(head) is not None and not self._active_pane(head),
                                     department=head.get("data-jf-department"))
            if link is not None and not link["href"].startswith(("#", "javascript:", "mailto:", "tel:")):
                section.job_url = urljoin(self.url, link["href"])
            self.fields(section, header, body)
            self.add(section)

    def _active_pane(self, node: Tag) -> bool:
        for el in [node, *node.parents]:
            if id(el) in self.pane_label:
                return bool({"active", "show"} & set(el.get("class") or []))
        return True

    def tables(self):
        for table in self.soup.find_all("table"):
            if self.excluded(table) or self.orphan_hidden(table):
                continue
            rows = table.find_all("tr")
            if len(rows) < 2:
                continue
            headers = [clean(cell.get_text(" ")) for cell in rows[0].find_all(["th", "td"])]
            column = next((index for index, name in enumerate(headers) if TABLE_TITLE.search(name)), None)
            if column is None or not self.context(table):
                continue
            for row in rows[1:]:
                cells = row.find_all("td")
                if len(cells) <= column:
                    continue
                title = title_of(cells[column])
                if not plausible_title(title):
                    continue
                section = VacancySection(title=title, container="table", tab=self.tab_of(table))
                for name, cell in zip(headers, cells, strict=False):
                    value = clean(cell.get_text(" "))[:120]
                    if not value or cell is cells[column]:
                        continue
                    if re.search(r"exp", name, re.I):
                        section.experience = value
                    elif re.search(r"location|city|place", name, re.I):
                        section.location = value
                    elif re.search(r"salary|ctc|stipend|package", name, re.I):
                        section.salary = value
                    elif re.search(r"type|nature", name, re.I):
                        section.employment_type = value
                    elif re.search(r"vacanc|opening|no\.?\s*of", name, re.I):
                        section.openings = value
                    elif re.search(r"qualif|skill|requirement|eligib", name, re.I):
                        section.requirements = value
                    elif re.search(r"descr|detail|summary", name, re.I):
                        section.description = value
                link = cells[column].find("a", href=True)
                if link is not None and not link["href"].startswith(("#", "javascript:", "mailto:", "tel:")):
                    section.job_url = urljoin(self.url, link["href"])
                if not section.description:
                    section.description = clean(row.get_text(" "))[:500]
                self.add(section)

    def run(self) -> DomScan:
        self.tabs()
        self.controls()
        self.blocks()
        self.tables()
        self.scan.sections = list(self.found.values())
        titles = {section.title.casefold() for section in self.scan.sections}
        self.scan.pending = [item for item in self.scan.pending
                             if item.get("details") or item["label"].casefold() not in titles]
        self.scan.rejected = [item for item in self.scan.rejected if item["title"].casefold() not in titles]
        return self.scan


def scan_document(html, url: str) -> DomScan:
    """Find every vacancy the document itself supports, plus the controls that still hide content."""
    soup = html if isinstance(html, BeautifulSoup) else BeautifulSoup(html or "", "html.parser")
    return _Parser(soup, url).run()
