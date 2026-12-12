import hashlib
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def canonical_url(value):
    try:
        u = urlsplit(value or "")
        if (
            u.scheme.lower() not in ("http", "https")
            or not u.hostname
            or u.username
            or u.password
        ):
            return ""
        query = [
            (k, v)
            for k, v in parse_qsl(u.query)
            if not k.lower().startswith("utm_")
            and k.lower() not in {"trk", "ref", "source", "fbclid", "gclid"}
        ]
        return urlunsplit(
            (
                u.scheme.lower(),
                u.netloc.lower(),
                u.path.rstrip("/") or "/",
                urlencode(sorted(query)),
                "",
            )
        )
    except ValueError:
        return ""


def fingerprint(job):
    if job.get("external_job_id") and job.get("source"):
        key = f"source:{job['source']}:{job['external_job_id']}"
    elif canonical_url(job.get("job_url")) and not job.get("url_shared"):
        key = "url:" + canonical_url(job["job_url"])
    else:
        key = "info:" + "|".join(
            re.sub(r"\s+", " ", str(job.get(k) or "").strip().lower())
            for k in ("company_id", "title", "location", "employment_type")
        )
    return hashlib.sha256(key.encode()).hexdigest()
