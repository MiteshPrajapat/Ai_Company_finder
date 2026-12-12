"""Deterministic salary, experience and eligibility rules.

Exact comparisons are done here in plain Python. Nothing in this module calls a
model, and unknown values are never treated as zero: they are reported as
``unknown`` and resolved by an explicit, configurable policy.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

CURRENCY_SYMBOLS = {
    "₹": "INR", "rs": "INR", "rs.": "INR", "inr": "INR", "rupees": "INR",
    "$": "USD", "usd": "USD", "us$": "USD",
    "€": "EUR", "eur": "EUR", "£": "GBP", "gbp": "GBP",
}
UNDISCLOSED = re.compile(
    r"competitive|not\s+disclosed|undisclosed|negotiable|as\s+per\s+(?:industry|company|norms)|"
    r"best\s+in\s+(?:the\s+)?industry|market\s+standard|doe\b|depending\s+on\s+experience", re.I)
_NUM = r"\d[\d,]*(?:\.\d+)?"
_PERIODS = (
    ("monthly", r"per\s*month|/\s*month|/\s*mo\b|a\s+month|monthly|p\.?\s?m\.?(?![a-z])|pm\b|/m\b|month"),
    ("annual", r"per\s*annum|per\s*year|/\s*year|/\s*yr|a\s+year|annually|annual|yearly|p\.?\s?a\.?(?![a-z])|lpa|ctc"),
    ("hourly", r"per\s*hour|/\s*hr|/\s*hour|an\s+hour|hourly"),
    ("weekly", r"per\s*week|/\s*week|weekly"),
)


@dataclass
class SalaryInfo:
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    currency: Optional[str] = None
    period: Optional[str] = None  # monthly, annual, hourly, weekly
    disclosed: bool = False
    raw: str = ""

    def monthly_range(self) -> Optional[tuple[float, float]]:
        """Monthly equivalent; only monthly and annual figures are comparable."""
        if not self.disclosed or self.minimum is None:
            return None
        high = self.maximum if self.maximum is not None else self.minimum
        if self.period == "monthly":
            return self.minimum, high
        if self.period == "annual":
            return self.minimum / 12.0, high / 12.0
        return None

    def annual_range(self) -> Optional[tuple[float, float]]:
        monthly = self.monthly_range()
        return (monthly[0] * 12.0, monthly[1] * 12.0) if monthly else None


def _to_number(token: str) -> Optional[float]:
    try:
        return float(token.replace(",", ""))
    except ValueError:
        return None


def parse_salary(text: Optional[str]) -> Optional[SalaryInfo]:
    """Parse a salary/stipend statement. Returns None when no pay statement exists."""
    if not text or not text.strip():
        return None
    raw = " ".join(text.split())
    lowered = raw.lower()
    if UNDISCLOSED.search(lowered) and not re.search(r"\d", lowered):
        return SalaryInfo(disclosed=False, raw=raw)
    if re.search(r"\bunpaid\b", lowered):
        return SalaryInfo(minimum=0.0, maximum=0.0, disclosed=True, raw=raw, period="monthly")

    currency = None
    for symbol, code in sorted(CURRENCY_SYMBOLS.items(), key=lambda item: -len(item[0])):
        pattern = re.escape(symbol) if not symbol.isalpha() else r"(?<![a-z])" + re.escape(symbol) + r"(?![a-z])"
        if re.search(pattern, lowered):
            currency = code
            break

    lakh = re.search(rf"({_NUM})\s*(?:(?:-|–|—|to)\s*({_NUM})\s*)?(?:lpa|lakhs?|lacs?|l\.?p\.?a\.?)(?![a-z])", lowered)
    if lakh:
        low = _to_number(lakh.group(1))
        high = _to_number(lakh.group(2)) if lakh.group(2) else None
        if low is None:
            return None
        return SalaryInfo(minimum=low * 100000, maximum=(high * 100000) if high else None,
                          currency=currency or "INR", period="annual", disclosed=True, raw=raw)

    amount = re.compile(
        rf"({_NUM})\s*(k\b)?\s*(?:(?:-|–|—|to)\s*(?:₹|rs\.?|inr|\$|usd|€|£)?\s*({_NUM})\s*(k\b)?)?")
    match = None
    fallback = None
    marker = re.compile(r"(?:₹|rs\.?|inr|\$|usd|us\$|€|£|eur|gbp)\s*$")
    suffix = re.compile(r"^\s*(?:inr|usd|eur|gbp|rupees|/-|per\b|a\s+(?:month|year)|/\s*(?:month|mo|year|yr|hr))")
    for candidate in amount.finditer(lowered):
        value = _to_number(candidate.group(1))
        if value is None:
            continue
        # An amount adjacent to a currency or pay period is a pay statement even when small
        # ("$500 per month"); other small numbers ("2 years") are incidental.
        if marker.search(lowered[max(0, candidate.start() - 4):candidate.start()]) or \
                suffix.search(lowered[candidate.end():candidate.end() + 12]):
            match = candidate
            break
        if fallback is None and (value >= 1000 or candidate.group(2)):
            fallback = candidate
    match = match or fallback
    if not match:
        return SalaryInfo(disclosed=False, raw=raw) if UNDISCLOSED.search(lowered) else None
    low = _to_number(match.group(1))
    high = _to_number(match.group(3)) if match.group(3) else None
    if match.group(2):
        low *= 1000
    if high is not None and (match.group(4) or (match.group(2) and high < 1000)):
        high *= 1000
    period = None
    best_distance = None
    for name, pattern in _PERIODS:
        for found in re.finditer(pattern, lowered):
            distance = found.start() - match.end()
            # Prefer the period phrase that follows the amount most closely.
            score = distance if distance >= 0 else 10_000 - distance
            if best_distance is None or score < best_distance:
                period, best_distance = name, score
    if high is not None and high < low:
        low, high = high, low
    return SalaryInfo(minimum=low, maximum=high, currency=currency, period=period, disclosed=True, raw=raw)


@dataclass
class ExperienceInfo:
    minimum_years: Optional[float] = None
    maximum_years: Optional[float] = None
    fresher_ok: Optional[bool] = None
    raw: str = ""


def parse_experience(text: Optional[str]) -> Optional[ExperienceInfo]:
    """Parse experience requirements such as '0-2 years', '3+ yrs', 'freshers welcome'."""
    if not text:
        return None
    lowered = " ".join(text.lower().split())
    years = r"(?:years?|yrs?)"
    if re.search(r"\bfreshers?\b|no\s+(?:prior\s+)?experience\s+(?:is\s+)?required|entry[\s-]level|"
                 r"recent\s+graduates?|graduate\s+(?:trainee|program)", lowered):
        return ExperienceInfo(minimum_years=0.0, maximum_years=None, fresher_ok=True, raw=text)
    rng = re.search(rf"(\d+(?:\.\d+)?)\s*(?:-|–|to)\s*(\d+(?:\.\d+)?)\s*\+?\s*{years}", lowered)
    if rng:
        low, high = float(rng.group(1)), float(rng.group(2))
        return ExperienceInfo(low, high, low == 0, text)
    plus = re.search(rf"(?:minimum|min\.?|at\s+least)?\s*(\d+(?:\.\d+)?)\s*\+\s*{years}", lowered) or \
        re.search(rf"(?:minimum|min\.?|at\s+least)\s*(?:of\s*)?(\d+(?:\.\d+)?)\s*{years}", lowered) or \
        re.search(rf"(\d+(?:\.\d+)?)\s*{years}\s+(?:of\s+)?(?:\w+\s+){{0,3}}experience", lowered)
    if plus:
        low = float(plus.group(1))
        return ExperienceInfo(low, None, low == 0, text)
    return None


INTERNSHIP_TERMS = re.compile(r"\bintern(?:ship)?s?\b|\btrainee\b|\bapprentice(?:ship)?\b", re.I)
EMPLOYMENT_PATTERNS = {
    "internship": INTERNSHIP_TERMS,
    "full_time": re.compile(r"full[\s-]?time|permanent", re.I),
    "part_time": re.compile(r"part[\s-]?time", re.I),
    "contract": re.compile(r"\bcontract(?:or|ual)?\b|freelance|temporary|fixed[\s-]term", re.I),
}
WORK_MODE_PATTERNS = {
    "remote": re.compile(r"\bremote\b|work\s+from\s+home|\bwfh\b", re.I),
    "hybrid": re.compile(r"\bhybrid\b", re.I),
    "onsite": re.compile(r"on[\s-]?site|in[\s-]?office|work\s+from\s+office", re.I),
}
LOCATION_ALIASES = {
    "bangalore": {"bengaluru", "bangalore"}, "bengaluru": {"bengaluru", "bangalore"},
    "delhi": {"delhi", "new delhi", "delhi ncr", "ncr"}, "new delhi": {"delhi", "new delhi"},
    "gurgaon": {"gurgaon", "gurugram"}, "gurugram": {"gurgaon", "gurugram"},
    "mumbai": {"mumbai", "bombay"}, "chennai": {"chennai", "madras"},
    "kolkata": {"kolkata", "calcutta"},
}


def detect_employment_type(text: str) -> Optional[str]:
    for name, pattern in EMPLOYMENT_PATTERNS.items():
        if pattern.search(text or ""):
            return name
    return None


def detect_work_mode(text: str) -> Optional[str]:
    for name, pattern in WORK_MODE_PATTERNS.items():
        if pattern.search(text or ""):
            return name
    return None


def location_matches(job_location: str, wanted: Iterable[str]) -> bool:
    lowered = (job_location or "").casefold()
    for place in wanted:
        key = place.casefold().strip()
        if any(alias in lowered for alias in LOCATION_ALIASES.get(key, {key})):
            return True
    return False


def parse_posted_date(value: Optional[str], now: Optional[datetime] = None) -> Optional[datetime]:
    if not value:
        return None
    now = now or datetime.now(timezone.utc)
    text = value.strip().lower()
    relative = re.search(r"(\d+)\+?\s*(minute|hour|day|week|month)s?\s+ago", text)
    if relative:
        amount, unit = int(relative.group(1)), relative.group(2)
        delta = {"minute": timedelta(minutes=amount), "hour": timedelta(hours=amount),
                 "day": timedelta(days=amount), "week": timedelta(weeks=amount),
                 "month": timedelta(days=30 * amount)}[unit]
        return now - delta
    if re.search(r"\btoday\b|just\s+posted|\bnew\b", text):
        return now
    if "yesterday" in text:
        return now - timedelta(days=1)
    for fmt in ("%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(value.strip(), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


@dataclass
class FilterPolicy:
    """What to do with jobs whose value is unknown. ``include`` keeps them as unconfirmed."""

    unknown_salary: str = "include"
    unknown_experience: str = "include"
    unknown_location: str = "include"
    unknown_employment_type: str = "include"
    unknown_posting_date: str = "include"


@dataclass
class EligibilityResult:
    status: str = "eligible"  # eligible | ineligible | unknown
    reasons: list[str] = field(default_factory=list)
    confirmed: dict = field(default_factory=dict)   # rule -> True/False, deterministic only
    unknown: list[str] = field(default_factory=list)
    skill_match: Optional[float] = None             # suitability signal, not a hard rule

    @property
    def keep(self) -> bool:
        return self.status != "ineligible"


def _job_text(job) -> str:
    parts = [getattr(job, name, None) for name in (
        "title", "description", "requirements", "employment_type", "experience", "salary",
        "location", "work_mode", "remote_type", "department")]
    return " ".join(str(part) for part in parts if part)


def evaluate_job(job, intent, policy: Optional[FilterPolicy] = None, now: Optional[datetime] = None) -> EligibilityResult:
    """Check a Job against a SearchIntent with deterministic rules.

    ``intent`` is a ``core.ai.search_intent.SearchIntent`` (duck-typed here to
    avoid importing model code into the filter layer).
    """
    policy = policy or FilterPolicy()
    result = EligibilityResult()
    text = _job_text(job)

    def unknown(rule: str, rule_policy: str):
        result.unknown.append(rule)
        if rule_policy == "exclude":
            result.status = "ineligible"
            result.reasons.append(f"{rule} unknown (policy excludes unknown)")

    def fail(rule: str, reason: str):
        result.confirmed[rule] = False
        result.status = "ineligible"
        result.reasons.append(reason)

    wanted_type = getattr(intent, "employment_type", None)
    if wanted_type:
        declared = detect_employment_type(" ".join(filter(None, [job.employment_type or "", job.title or ""])))
        found = declared or detect_employment_type(text)
        if found is None:
            unknown("employment_type", policy.unknown_employment_type)
        elif found == wanted_type or (wanted_type == "internship" and INTERNSHIP_TERMS.search(text)):
            result.confirmed["employment_type"] = True
        else:
            fail("employment_type", f"employment type {found} does not match {wanted_type}")

    locations = list(getattr(intent, "locations", None) or [])
    if locations:
        modes = set(getattr(intent, "work_modes", None) or [])
        job_location = " ".join(filter(None, [job.location or ""]))
        if job_location and location_matches(job_location, locations):
            result.confirmed["location"] = True
        elif "remote" in modes and WORK_MODE_PATTERNS["remote"].search(text):
            result.confirmed["location"] = True
        elif job_location:
            fail("location", f"location '{job_location}' is not one of {', '.join(locations)}")
        else:
            unknown("location", policy.unknown_location)

    modes = list(getattr(intent, "work_modes", None) or [])
    if modes:
        found_mode = detect_work_mode(" ".join(filter(None, [job.work_mode or "", job.remote_type or ""]))) \
            or detect_work_mode(text)
        if found_mode is None:
            result.unknown.append("work_mode")
        elif found_mode in modes:
            result.confirmed["work_mode"] = True
        else:
            fail("work_mode", f"work mode {found_mode} not requested")

    minimum_pay = getattr(intent, "minimum_stipend", None) or getattr(intent, "minimum_salary", None)
    paid_only = bool(getattr(intent, "paid_only", False))
    if minimum_pay or paid_only:
        salary = parse_salary(job.salary) if job.salary else None
        if salary is None and job.description:
            salary = parse_salary(_salary_sentence(job.description))
        if salary is None or not salary.disclosed:
            if re.search(r"\bunpaid\b", text, re.I) and paid_only:
                fail("salary", "position is unpaid")
            else:
                unknown("salary", policy.unknown_salary)
        elif paid_only and (salary.maximum or salary.minimum or 0) <= 0:
            fail("salary", "position is unpaid")
        elif minimum_pay:
            wanted_currency = getattr(intent, "currency", None)
            if wanted_currency and salary.currency and salary.currency != wanted_currency:
                result.unknown.append("salary_currency")
                if policy.unknown_salary == "exclude":
                    fail("salary", f"salary currency {salary.currency} differs from {wanted_currency}")
            else:
                wanted_period = getattr(intent, "salary_period", None) or "monthly"
                offered = salary.monthly_range() if wanted_period == "monthly" else salary.annual_range()
                if offered is None:
                    unknown("salary", policy.unknown_salary)
                elif offered[1] >= float(minimum_pay):
                    result.confirmed["salary"] = True
                else:
                    fail("salary", f"pay {offered[1]:.0f}/{wanted_period} below minimum {float(minimum_pay):.0f}")
        else:
            result.confirmed["salary"] = True

    level = getattr(intent, "experience_level", None)
    max_years = getattr(intent, "max_experience_years", None)
    if level == "fresher" and max_years is None:
        max_years = 1.0
    if level or max_years is not None:
        experience = parse_experience(job.experience) if job.experience else None
        experience = experience or parse_experience(text)
        if experience is None:
            if level == "fresher" and INTERNSHIP_TERMS.search(text):
                result.confirmed["experience"] = True
            else:
                unknown("experience", policy.unknown_experience)
        elif experience.minimum_years is not None and max_years is not None and experience.minimum_years > max_years:
            fail("experience", f"requires {experience.minimum_years:g}+ years")
        else:
            result.confirmed["experience"] = True

    within = getattr(intent, "posted_within_days", None)
    if within:
        posted = parse_posted_date(getattr(job, "posted_date", None) or getattr(job, "posted_at", None), now)
        if posted is None:
            unknown("posting_date", policy.unknown_posting_date)
        elif posted < (now or datetime.now(timezone.utc)) - timedelta(days=int(within)):
            fail("posting_date", f"posted more than {within} days ago")
        else:
            result.confirmed["posting_date"] = True

    skills = [skill.casefold() for skill in (getattr(intent, "skills", None) or [])]
    if skills:
        lowered = text.casefold()
        result.skill_match = round(sum(1 for skill in skills if skill in lowered) / len(skills), 2)

    if result.status != "ineligible" and result.unknown:
        result.status = "unknown" if not result.confirmed else "eligible"
    return result


def _salary_sentence(description: str) -> str:
    match = re.search(r"[^.\n]*(?:salary|stipend|ctc|compensation|pay|lpa|₹|\$|inr|per\s+month)[^.\n]*",
                      description, re.I)
    return match.group(0) if match else ""


def annotate_job(job) -> None:
    """Fill structured salary fields from evidence already present on the job."""
    source = job.salary or _salary_sentence(job.description or "")
    salary = parse_salary(source) if source else None
    if salary and salary.disclosed and salary.minimum is not None:
        if job.salary_min is None:
            job.salary_min = salary.minimum
        if job.salary_currency is None and salary.currency:
            job.salary_currency = salary.currency
        if not job.salary:
            job.salary = salary.raw[:200]
    if not job.employment_type:
        found = detect_employment_type(job.title or "")
        if found:
            job.employment_type = {"internship": "Internship", "full_time": "Full Time",
                                   "part_time": "Part Time", "contract": "Contract"}[found]
