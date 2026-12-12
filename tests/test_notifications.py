import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO
from threading import Lock

import pytest

from database.database import Database
from database.models import Company, Job
from database.repositories import CompaniesRepository, JobsRepository
from notifications.config import NotificationConfig
from notifications.digest_service import DigestService, due_slot
from notifications.email_service import DeliveryOutcome, SMTPEmailService
from notifications.repository import NotificationRepository
from notifications.schemas import Subscription
from notifications.security import AuthorizationError
from notifications.web import create_app


class FakeSMTP:
    def __init__(self):
        self.messages = []
        self.verifications = []
        self.outcomes = []
        self.lock = Lock()

    def send(self, *args):
        with self.lock:
            self.messages.append(args)
            return self.outcomes.pop(0) if self.outcomes else DeliveryOutcome("SENT")

    def send_verification(self, subscriber, url):
        self.verifications.append((subscriber, url))
        return DeliveryOutcome("SENT")


@pytest.fixture
def system(tmp_path):
    db = Database(str(tmp_path / "jobs.db"))
    company = CompaniesRepository(db).upsert(
        Company(name="Example Labs", company_key="example", normalized_name="example")
    )
    config = NotificationConfig(
        database_path=db.db_path,
        signing_secret="s" * 40,
        admin_token="a" * 40,
        smtp_host="smtp.example.com",
        emails_per_minute=600,
    )
    smtp = FakeSMTP()
    digest = DigestService(NotificationRepository(db.db_path), config, smtp)
    yield db, company, digest, smtp
    db.close()


def subscribe(system, email="person@example.com", **preferences):
    _, _, digest, smtp = system
    result = digest.subscriptions.subscribe(
        Subscription(name="Alex", email=email, consent=True, **preferences)
    )
    assert result["status"] == "verification_requested"
    token = smtp.verifications[-1][1].split("token=")[1]
    result = digest.subscriptions.verify(token)
    subscriber = digest.subscriptions.authorize(result["management_token"])
    return subscriber, result["management_token"]


def job(system, suffix="1", **kwargs):
    db, company, _, _ = system
    data = dict(
        company_id=company,
        title="Python Developer",
        job_url=f"https://example.com/jobs/{suffix}",
        location="Bengaluru",
        skills=["Python", "SQL"],
        employment_type="Full Time",
        work_mode="Remote",
    )
    data.update(kwargs)
    return JobsRepository(db).upsert(Job(**data))


def expire_retry(digest):
    with digest.repo.connection(write=True) as c:
        c.execute(
            "UPDATE email_batches SET next_retry_at='2000-01-01 00:00:00' WHERE delivery_status='FAILED'"
        )


def test_new_jobs_once_per_subscriber_and_restart(system):
    s, _ = subscribe(system)
    first = job(system)
    digest, smtp = system[2:]
    assert digest.run()["sent"] == 1
    assert digest.run()["sent"] == 0
    updated = JobsRepository(system[0]).get_by_id(first)
    first_seen = updated.first_seen_at
    updated.description = "Updated requirements"
    JobsRepository(system[0]).upsert(updated)
    assert JobsRepository(system[0]).get_by_id(first).first_seen_at == first_seen
    restarted = DigestService(
        NotificationRepository(system[0].db_path), digest.config, smtp
    )
    assert restarted.run()["sent"] == 0
    job(system, "2")
    assert restarted.run()["sent"] == 1
    other, _ = subscribe(system, "other@example.com")
    assert restarted.run()["sent"] == 1
    assert len(restarted.repo.history(other["id"])) == 2
    assert len(restarted.repo.history(s["id"])) == 2
    assert len(smtp.messages) == 3


def test_empty_no_email(system):
    subscribe(system)
    assert system[2].run()["sent"] == 0
    assert not system[3].messages


@pytest.mark.parametrize(
    "values",
    [
        {"application_deadline": "2000-01-01"},
        {"is_active": False},
        {"job_url": "javascript:alert(1)"},
        {"application_deadline": "unknown-date"},
        {"posted_at": "2000-01-01"},
    ],
)
def test_invalid_expired_inactive_jobs_excluded(system, values):
    subscribe(system)
    job(system, **values)
    assert system[2].run()["sent"] == 0


def test_unverified_and_unsubscribed_never_sent(system):
    _, _, d, smtp = system
    d.subscriptions.subscribe(
        Subscription(name="Alex", email="test@example.com", consent=True)
    )
    job(system)
    assert d.run()["sent"] == 0
    token = d.subscriptions.verify(smtp.verifications[0][1].split("token=")[1])[
        "management_token"
    ]
    d.subscriptions.unsubscribe(token)
    assert d.run()["sent"] == 0
    with pytest.raises(AuthorizationError):
        d.subscriptions.authorize(token)


def test_temporary_failure_backoff_and_success(system):
    s, _ = subscribe(system)
    job(system)
    d, smtp = system[2:]
    smtp.outcomes = [
        DeliveryOutcome("FAILED", True, "SMTP RCPT rejected (450)"),
        DeliveryOutcome("SENT"),
    ]
    assert d.run()["failed"] == 1
    history = d.repo.history(s["id"])
    assert history[0]["delivery_status"] == "FAILED" and history[0]["sent_at"] is None
    assert d.run(retries_only=True)["sent"] == 0
    expire_retry(d)
    assert d.run(retries_only=True)["sent"] == 1
    assert smtp.messages[0][-1] == smtp.messages[1][-1]
    assert d.repo.history(s["id"])[0]["attempt_count"] == 2


@pytest.mark.parametrize(
    "outcome",
    [
        DeliveryOutcome("UNKNOWN", False, "Lost DATA response"),
        DeliveryOutcome("FAILED", False, "SMTP RCPT rejected (550)"),
    ],
)
def test_uncertain_and_permanent_never_retry(system, outcome):
    subscribe(system)
    job(system)
    d, smtp = system[2:]
    smtp.outcomes = [outcome]
    d.run()
    expire_retry(d)
    d.run(retries_only=True)
    d.run()
    assert len(smtp.messages) == 1


def test_retries_limited_to_three(system):
    s, _ = subscribe(system)
    job(system)
    d, smtp = system[2:]
    smtp.outcomes = [DeliveryOutcome("FAILED", True)] * 6
    d.run()
    for _ in range(5):
        expire_retry(d)
        d.run(retries_only=True)
    assert len(smtp.messages) == 4
    assert d.repo.history(s["id"])[0]["attempt_count"] == 4


def test_concurrent_workers_claim_once(system):
    subscribe(system)
    job(system)
    d, smtp = system[2:]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: d.run(), range(4)))
    assert sum(r["sent"] for r in results) == 1
    assert len(smtp.messages) == 1


def test_duplicate_urls_and_source_updates(system):
    subscribe(system)
    a = job(system, job_url="https://example.com/jobs/1?utm_source=test")
    b = job(system, job_url="https://example.com/jobs/1?utm_medium=email")
    assert a == b
    assert system[2].run()["jobs_notified"] == 1


def test_same_title_distinct_locations_preserved(system):
    a = job(system, "a", location="Delhi")
    b = job(system, "b", location="Mumbai")
    assert a != b


@pytest.mark.parametrize(
    "changes",
    [
        {"location": "Mumbai"},
        {"job_title": "Senior Python Developer"},
        {"job_title": "Java Developer"},
        {"employment_type": "Internship"},
        {"source_job_id": "different-position"},
    ],
)
def test_scraper_dedup_preserves_explicitly_distinct_positions(system, changes):
    from core.deduplication_service import DeduplicationService
    from database.models import NormalizedJob, JobSource
    from database.repositories import JobSourcesRepository

    db, _, _, _ = system
    service = DeduplicationService(
        companies_repo=CompaniesRepository(db),
        jobs_repo=JobsRepository(db),
        sources_repo=JobSourcesRepository(db),
    )
    existing = Job(
        title="Python Developer",
        location="Delhi",
        employment_type="Full-time",
        sources=[
            JobSource(
                source="career_portal",
                source_job_id="first",
                source_url="https://example.com/a",
            )
        ],
    )
    data = dict(
        company_name="Example Labs",
        job_title="Python Developer",
        location="Delhi",
        employment_type="Full-time",
        source="career_portal",
        source_url="https://example.com/b",
    )
    data.update(changes)
    incoming = NormalizedJob(**data)
    score = service.calculate_job_similarity(
        existing, incoming, service.normalizer.normalize_job_title(incoming.job_title)
    )
    assert score < service.merge_threshold


def test_preferences_are_deterministic_and_no_ai_required(system):
    subscribe(
        system,
        preferred_job_roles=["Python"],
        preferred_locations=["Bengaluru"],
        preferred_skills=["python", "sql"],
        remote_preference="remote",
        employment_type="Full-time",
    )
    job(system)
    job(system, "bad-role", title="Java Developer")
    job(system, "bad-location", location="Delhi")
    job(system, "bad-mode", work_mode="Hybrid")
    job(system, "bad-skills", skills=["Python"])
    assert system[2].run()["jobs_notified"] == 1


def test_salary_requires_known_currency_and_annual_amount(system):
    subscribe(system, minimum_salary=500000, salary_currency="INR")
    job(system, "unknown", salary="Competitive")
    job(system, "usd", salary_min=600000, salary_currency="USD")
    job(system, "under", salary_min=400000, salary_currency="INR")
    job(system, "match", salary_min=600000, salary_currency="INR")
    assert system[2].run()["jobs_notified"] == 1


def test_preview_is_read_only_and_escaped(system):
    s, _ = subscribe(system)
    job(system, title='<img src=x onerror="alert(1)">')
    d = system[2]
    preview = d.preview(s["id"])
    assert "&lt;img" in preview["html"]
    assert not d.repo.history(s["id"])
    assert not system[3].messages


def test_missed_schedule_and_initial_lookback_recovery(system):
    s, _ = subscribe(system)
    job(system)
    d = system[2]
    old = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    with d.repo.connection(write=True) as c:
        c.execute("UPDATE subscribers SET created_at=? WHERE id=?", (old, s["id"]))
        c.execute("UPDATE jobs SET first_seen_at=?", (old,))
    assert d.run(scheduled=True)["sent"] == 1
    assert d.run(scheduled=True)["sent"] == 0


def test_new_subscriber_does_not_receive_historical_backlog(system):
    subscribe(system)
    job(system)
    with system[2].repo.connection(write=True) as c:
        c.execute("UPDATE jobs SET first_seen_at=datetime('now','-3 days')")
    assert system[2].run()["sent"] == 0


def test_schedule_timezone(system):
    s, _ = subscribe(system)
    s["created_at"] = "2026-01-01 00:00:00"
    s["last_digest_date"] = "2026-01-01"
    # 02:30 UTC is 08:00 Asia/Kolkata.
    assert due_slot(s, datetime(2026, 1, 2, 2, 29, tzinfo=timezone.utc)) is None
    assert due_slot(s, datetime(2026, 1, 2, 2, 30, tzinfo=timezone.utc)) == "2026-01-02"


def test_crash_recovery_blocks_uncertain_batch(system):
    s, _ = subscribe(system)
    job(system)
    d = system[2]
    bid = d.claim(s["id"])
    with d.repo.connection(write=True) as c:
        c.execute(
            "UPDATE email_batches SET delivery_status='PROCESSING',updated_at=datetime('now','-20 minutes') WHERE id=?",
            (bid,),
        )
        c.execute(
            "UPDATE job_notification_history SET delivery_status='PROCESSING' WHERE email_batch_id=?",
            (bid,),
        )
    d.recover()
    d.run()
    assert not system[3].messages
    assert d.repo.history(s["id"])[0]["delivery_status"] == "UNKNOWN"


def test_pending_batch_recovers_before_smtp(system):
    s, _ = subscribe(system)
    job(system)
    d = system[2]
    d.claim(s["id"])
    assert d.run()["sent"] == 1


def test_unauthorized_subscription_access_and_verification_replay(system):
    s, token = subscribe(system)
    d, smtp = system[2:]
    with pytest.raises(AuthorizationError):
        d.subscriptions.authorize(token + "x")
    with pytest.raises(AuthorizationError):
        d.subscriptions.verify(smtp.verifications[0][1].split("token=")[1])
    before = d.repo.subscriber(s["id"])
    d.subscriptions.subscribe(
        Subscription(
            name="Attacker",
            email="PERSON@EXAMPLE.COM",
            preferred_job_roles=["CEO"],
            consent=True,
        )
    )
    after = d.repo.subscriber(s["id"])
    assert before == after


def test_migration_idempotent_preserves_history(system):
    subscribe(system)
    job(system)
    d = system[2]
    d.run()
    db2 = Database(system[0].db_path)
    db2.init_schema()
    assert d.repo.statistics()["jobs_notified"] == 1
    with pytest.raises(sqlite3.IntegrityError):
        with d.repo.connection(write=True) as c:
            c.execute(
                "INSERT INTO job_notification_history(subscriber_id,job_id,email_batch_id,delivery_status,created_at,updated_at) SELECT subscriber_id,job_id,email_batch_id,delivery_status,created_at,updated_at FROM job_notification_history"
            )
    db2.close()


def test_database_explicit_paths_are_isolated(tmp_path):
    a, b = Database(str(tmp_path / "a.db")), Database(str(tmp_path / "b.db"))
    assert a is not b and a.db_path != b.db_path
    a.close()
    b.close()


def web_request(app, path, method="GET", query="", body=b""):
    response = []
    content = b"".join(
        app(
            {
                "PATH_INFO": path,
                "REQUEST_METHOD": method,
                "QUERY_STRING": query,
                "CONTENT_LENGTH": str(len(body)),
                "wsgi.input": BytesIO(body),
                "REMOTE_ADDR": "127.0.0.1",
            },
            lambda status, headers: response.append((status, headers)),
        )
    )
    return response[0][0], content


def test_email_scanner_get_does_not_activate_or_unsubscribe(system):
    d, smtp = system[2:]
    d.subscriptions.subscribe(
        Subscription(name="Alex", email="web@example.com", consent=True)
    )
    token = smtp.verifications[0][1].split("token=")[1]
    app = create_app(d)
    status, _ = web_request(app, "/verify", query="token=" + token)
    assert status == "200 OK"
    assert d.repo.statistics()["active_subscribers"] == 0
    status, _ = web_request(app, "/verify", "POST", body=("token=" + token).encode())
    assert status == "200 OK" and d.repo.statistics()["active_subscribers"] == 1
    assert web_request(app, "/manage", query="token=invalid")[0] == "403 Forbidden"


@pytest.mark.parametrize(
    "stage,expected,retryable",
    [
        ("mail", "FAILED", True),
        ("rcpt", "FAILED", True),
        ("data", "UNKNOWN", False),
        ("success", "SENT", False),
    ],
)
def test_smtp_stage_aware_outcomes(system, monkeypatch, stage, expected, retryable):
    class SMTP:
        def __init__(self, *a, **kw):
            pass

        def ehlo(self):
            pass

        def starttls(self, **kw):
            pass

        def mail(self, sender):
            if stage == "mail":
                raise OSError("connection lost")
            return 250, b"ok"

        def rcpt(self, recipient):
            return (450, b"retry") if stage == "rcpt" else (250, b"ok")

        def data(self, data):
            if stage == "data":
                raise OSError("connection lost")
            assert b"multipart/alternative" in data
            return 250, b"accepted"

        def close(self):
            raise OSError("close failed")

    monkeypatch.setattr("smtplib.SMTP", SMTP)
    result = SMTPEmailService(system[2].config).send(
        "person@example.com", "Subject", "Plain", "<p>HTML</p>", "<stable@example.com>"
    )
    assert result.status == expected and result.retryable == retryable


def test_pre_send_revalidation_after_unsubscribe_or_expiry(system):
    s, token = subscribe(system)
    job(system)
    d = system[2]
    batch = d.claim(s["id"])
    d.subscriptions.unsubscribe(token)
    assert d.deliver(batch) == "FAILED"
    assert not system[3].messages


def test_rate_limit_is_persistent(system):
    d = system[2]
    for _ in range(3):
        d.subscriptions.resend_verification("nobody@example.com")
    with pytest.raises(ValueError, match="Rate limit"):
        d.subscriptions.resend_verification("nobody@example.com")
