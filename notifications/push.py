"""Incrementally synchronize jobs to a remote notification host over authenticated HTTPS."""

import hashlib
import os
from urllib.parse import urlsplit
from uuid import uuid4

import requests

from .bootstrap import build
from .identity import canonical_url
from .repository import utcnow


def push_jobs():
    url = os.getenv("NOTIFY_SYNC_URL", "").rstrip("/")
    token = os.getenv("NOTIFY_SYNC_TOKEN", "")
    if not url:
        return {"status": "disabled", "accepted": 0}
    if urlsplit(url).scheme != "https" or len(token) < 32:
        raise ValueError(
            "Remote synchronization requires HTTPS and a secure NOTIFY_SYNC_TOKEN."
        )
    digest = build()
    repo = digest.repo
    destination = hashlib.sha256(url.encode()).hexdigest()
    marker = "sync_cursor:" + destination
    with repo.connection(write=True) as c:
        c.execute(
            "INSERT OR IGNORE INTO service_state(name,value) VALUES ('sync_source_id',?)",
            (uuid4().hex,),
        )
        source_id = c.execute(
            "SELECT value FROM service_state WHERE name='sync_source_id'"
        ).fetchone()[0]
    cutoff = repo.state(marker) or "1970-01-01 00:00:00"
    started = utcnow()
    accepted = 0
    # Use inclusive timestamps; repeated boundary rows update existing identities.
    with repo.connection() as c, requests.Session() as client:
        cursor = c.execute(
            """SELECT j.*,c.name company_name,COALESCE(c.website_url,c.website) company_website
            FROM jobs j JOIN companies c ON c.id=j.company_id WHERE j.updated_at>=? AND j.updated_at<=?
            ORDER BY j.updated_at,j.id""",
            (cutoff, started),
        )
        while rows := cursor.fetchmany(100):
            batch = []
            for row in rows:
                job = dict(row)
                if not canonical_url(job["job_url"]):
                    continue
                from .sync import FeedJob

                item = {
                    key: job[key]
                    for key in FeedJob.model_fields
                    if key in job and job[key] is not None
                }
                item["skills"] = [
                    r[0]
                    for r in c.execute(
                        "SELECT skill FROM job_skills WHERE job_id=?", (job["id"],)
                    )
                ]
                item["source"] = "desktop"
                item["external_job_id"] = source_id + ":" + str(job["id"])
                item["company_website"] = canonical_url(job["company_website"]) or None
                batch.append(FeedJob(**item).model_dump(mode="json"))
            if batch:
                response = client.post(
                    url + "/api/jobs",
                    json=batch,
                    headers={"Authorization": "Bearer " + token},
                    timeout=30,
                )
                response.raise_for_status()
                accepted += response.json()["accepted"]
    repo.state(marker, started)
    return {"status": "synced", "accepted": accepted}


if __name__ == "__main__":
    print(push_jobs())
