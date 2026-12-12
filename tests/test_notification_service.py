import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

import pytest
from test_notifications import job, subscribe, web_request
from test_notifications import system as system

from notifications.migrations import migrate
from notifications.repository import NotificationRepository
from notifications.scheduler import NotificationScheduler
from notifications.sync import import_jobs
from notifications.web import create_app


def test_headless_service_health_and_graceful_shutdown(tmp_path):
    root = Path(__file__).resolve().parent.parent
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = dict(
        os.environ,
        DATABASE_PATH=str(tmp_path / "service.db"),
        SMTP_HOST="smtp.invalid",
        SMTP_USERNAME="",
        SMTP_PASSWORD="",
        SMTP_FROM="alerts@example.com",
        NOTIFY_SIGNING_SECRET="test-signing-secret-" * 3,
        NOTIFY_ADMIN_TOKEN="test-admin-token-" * 3,
        NOTIFY_HOST="127.0.0.1",
        NOTIFY_PORT=str(port),
        NOTIFY_PUBLIC_URL=f"http://127.0.0.1:{port}",
    )
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    with (tmp_path / "service.log").open("wb") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "notifications"],
            cwd=root,
            env=env,
            stdout=log,
            stderr=log,
            **options,
        )
        try:
            deadline = time.monotonic() + 30
            healthy = False
            while time.monotonic() < deadline and proc.poll() is None:
                try:
                    with urlopen(
                        f"http://127.0.0.1:{port}/health", timeout=1
                    ) as response:
                        healthy = json.load(response)["healthy"]
                        if healthy:
                            break
                except (URLError, OSError):
                    time.sleep(0.1)
            assert healthy, (tmp_path / "service.log").read_text(errors="replace")
            repo = NotificationRepository(env["DATABASE_PATH"])
            assert repo.statistics()["total_subscribers"] == 0
            repo.state("stop_requested", "1")
            proc.wait(timeout=15)
            assert proc.returncode == 0
            assert repo.state("scheduler_heartbeat") == ""
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)


def test_scheduler_tick_recovers_due_subscription_without_ui(system):
    s, _ = subscribe(system)
    job(system)
    d = system[2]
    with d.repo.connection(write=True) as c:
        c.execute("UPDATE subscribers SET created_at=datetime('now','-2 days')")
    scheduler = NotificationScheduler(d)
    scheduler.tick()
    scheduler.tick()
    assert len(system[3].messages) == 1
    assert d.repo.state("scheduler_heartbeat")


def test_sync_updates_preserve_delivery_history(system):
    subscribe(system)
    d = system[2]
    record = {
        "company_name": "Remote Inc",
        "title": "Engineer",
        "job_url": "https://example.com/remote/1",
        "source": "desktop",
        "external_job_id": "origin:1",
        "description": "Python",
    }
    first = import_jobs(d.config, [record])["job_ids"]
    assert d.run()["sent"] == 1
    record["description"] = "Updated requirements"
    assert import_jobs(d.config, [record])["job_ids"] == first
    assert d.run()["sent"] == 0
    assert d.repo.statistics()["jobs_notified"] == 1


def test_sync_does_not_rejuvenate_old_jobs(system):
    subscribe(system)
    d = system[2]
    record = {
        "company_name": "Remote Inc",
        "title": "Engineer",
        "job_url": "https://example.com/old/1",
        "source": "desktop",
        "external_job_id": "origin:old",
        "first_seen_at": "2020-01-01 00:00:00",
    }
    import_jobs(d.config, [record])
    assert d.run()["sent"] == 0
    assert (
        web_request(
            create_app(d), "/api/jobs", "POST", body=json.dumps([record]).encode()
        )[0]
        == "403 Forbidden"
    )


def test_sync_url_and_source_identity_aliases(system):
    original = job(system)
    d = system[2]
    record = {
        "company_name": "Example Labs",
        "title": "Python Developer",
        "job_url": "https://example.com/jobs/1",
        "source": "desktop",
        "external_job_id": "origin:1",
    }
    assert import_jobs(d.config, [record])["job_ids"] == [original]


def test_legacy_schema_additive_migration(tmp_path):
    import sqlite3

    c = sqlite3.connect(tmp_path / "legacy.db")
    c.row_factory = sqlite3.Row
    c.execute(
        "CREATE TABLE jobs(id INTEGER PRIMARY KEY,company_id INTEGER,title TEXT,job_url TEXT,location TEXT,employment_type TEXT,created_at TEXT,posted_date TEXT,is_active INTEGER)"
    )
    c.execute(
        "INSERT INTO jobs VALUES (7,2,'Python Developer','https://example.com/7','Remote','Full-time','2026-01-01 00:00:00','Yesterday',1)"
    )
    c.commit()
    migrate(c)
    migrate(c)
    row = c.execute("SELECT * FROM jobs WHERE id=7").fetchone()
    assert row["title"] == "Python Developer"
    assert row["first_seen_at"] == "2026-01-01 00:00:00"
    assert row["posted_at"] is None and row["job_fingerprint"]
    c.close()


def test_resubscribe_requires_fresh_inbox_verification(system):
    s, token = subscribe(system)
    d, smtp = system[2:]
    d.subscriptions.unsubscribe(token)
    from notifications.schemas import Subscription

    d.subscriptions.subscribe(
        Subscription(name="Alex", email="person@example.com", consent=True)
    )
    assert d.repo.statistics()["active_subscribers"] == 0
    new_token = smtp.verifications[-1][1].split("token=")[1]
    d.subscriptions.verify(new_token)
    assert d.repo.statistics()["active_subscribers"] == 1


def test_bad_configuration_does_not_reserve_jobs(system):
    subscribe(system)
    job(system)
    d = system[2]
    d.config.smtp_host = ""
    with pytest.raises(ValueError, match="SMTP_HOST"):
        d.run()
    assert not d.repo.history()


def test_missing_smtp_password_preserves_unsent_jobs(system, monkeypatch):
    from notifications.email_service import SMTPEmailService

    subscribe(system)
    job(system)
    digest = system[2]
    digest.config.smtp_username = "sender@example.com"
    digest.config.smtp_password = ""

    def unexpected_connection(*args, **kwargs):
        pytest.fail("Incomplete credentials must not start an SMTP connection")

    monkeypatch.setattr("smtplib.SMTP", unexpected_connection)
    with pytest.raises(ValueError, match="SMTP_PASSWORD"):
        digest.run()
    assert not digest.repo.history()
    outcome = SMTPEmailService(digest.config).send(
        "recipient@example.com", "Test", "Plain", "<p>Test</p>", "<test@example.com>"
    )
    assert outcome.status == "FAILED"
    assert outcome.error == "SMTP password is not configured"
