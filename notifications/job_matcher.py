import re
from datetime import datetime, timedelta, timezone

from .identity import canonical_url


def contains(text, term):
    return (
        re.search(r"(?<!\w)" + re.escape(term.lower()) + r"(?!\w)", text.lower())
        is not None
    )


def match_score(job, preferences):
    p = preferences
    title = job.get("title") or ""
    text = " ".join(
        str(job.get(k) or "")
        for k in ("title", "description", "requirements", "skills")
    )
    roles, locations, skills = (
        p.get(k, [])
        for k in ("preferred_job_roles", "preferred_locations", "preferred_skills")
    )
    if roles and not any(contains(title, r) for r in roles):
        return None
    if locations and not any(
        contains(job.get("location") or "", loc) for loc in locations
    ):
        return None
    if skills and not all(contains(text, skill) for skill in skills):
        return None
    mode = " ".join(
        str(job.get(k) or "") for k in ("remote_type", "work_mode", "location")
    ).lower()
    remote = p.get("remote_preference", "any")
    if remote != "any":
        expected = {
            "onsite": ("on-site", "onsite", "on site"),
            "remote": ("remote",),
            "hybrid": ("hybrid",),
        }[remote]
        if not any(v in mode for v in expected) or (
            remote == "remote" and "hybrid" in mode
        ):
            return None
    normalize = lambda value: re.sub(r"[^a-z0-9]", "", value.lower())
    if p.get("employment_type") and normalize(p["employment_type"]) != normalize(
        job.get("employment_type") or ""
    ):
        return None
    if p.get("experience_level") and not contains(
        job.get("experience") or "", p["experience_level"]
    ):
        return None
    if p.get("minimum_salary") is not None:
        # Never infer currency or annualize an unstructured salary/stipend.
        if (
            job.get("salary_min") is None
            or (job.get("salary_currency") or "").upper()
            != p.get("salary_currency", "INR").upper()
        ):
            return None
        if job["salary_min"] < p["minimum_salary"]:
            return None
    if (
        not title.strip()
        or not (job.get("company_name") or "").strip()
        or not canonical_url(job.get("job_url"))
    ):
        return None
    return 20 * len(skills) + 10 * len(roles) + int(job.get("relevance_score") or 0)


def candidates(conn, config, subscriber, limit=None, unsent=True, hours=None):
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=config.freshness_days)
    if hours is not None:
        cutoff = max(cutoff, now - timedelta(hours=hours))
    elif not subscriber.get("last_notification_at"):
        # Anchor to enrollment, so jobs are not lost when the first scheduled execution is delayed.
        joined = datetime.fromisoformat(subscriber["created_at"]).replace(
            tzinfo=timezone.utc
        )
        cutoff = max(cutoff, joined - timedelta(hours=config.initial_lookback_hours))
    sql = """SELECT j.*, c.name company_name, COALESCE(c.website_url,c.website) company_website,
        (SELECT group_concat(skill, ', ') FROM job_skills sk WHERE sk.job_id=j.id) skills
        FROM jobs j JOIN companies c ON c.id=j.company_id
        WHERE j.is_active=1 AND j.first_seen_at >= ?
        AND (j.posted_at IS NULL OR julianday(j.posted_at)>=julianday(?))
        AND (j.application_deadline IS NULL OR
             julianday(CASE WHEN length(j.application_deadline)=10 THEN j.application_deadline || ' 23:59:59' ELSE j.application_deadline END)>=julianday('now'))
    """
    params = [
        cutoff.strftime("%Y-%m-%d %H:%M:%S"),
        (now - timedelta(days=config.freshness_days)).strftime("%Y-%m-%d %H:%M:%S"),
    ]
    if unsent:
        sql += """ AND NOT EXISTS (SELECT 1 FROM job_notification_history h
            WHERE h.subscriber_id=? AND h.job_id=j.id)
            AND NOT EXISTS (SELECT 1 FROM jobs old INDEXED BY idx_jobs_fingerprint
                JOIN job_notification_history h ON h.job_id=old.id AND h.subscriber_id=?
                WHERE old.job_fingerprint=j.job_fingerprint)"""
        params.extend([subscriber["id"], subscriber["id"]])
    sql += " ORDER BY j.first_seen_at DESC, j.id DESC"
    limit = limit or config.batch_size
    cursor = conn.execute(sql, params)
    ranked = []
    # Scan in bounded pages; keep only the highest-scoring requested results in memory.
    while rows := cursor.fetchmany(250):
        for row in rows:
            job = dict(row)
            score = match_score(job, subscriber["preferences"])
            if score is not None:
                job["match_score"] = score
                ranked.append(job)
        ranked.sort(
            key=lambda j: (j["match_score"], j["first_seen_at"], j["id"]), reverse=True
        )
        unique = {}
        for job in ranked:
            unique.setdefault(job["job_fingerprint"] or str(job["id"]), job)
        ranked = list(unique.values())[:limit]
    return ranked
