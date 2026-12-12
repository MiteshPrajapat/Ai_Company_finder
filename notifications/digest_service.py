import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .job_matcher import candidates, match_score
from .repository import utcnow
from .security import rate_limit
from .subscriptions import SubscriptionService

log = logging.getLogger(__name__)
RETRY_MINUTES = (5, 15, 30)


def due_slot(subscriber, now=None):
    now = now or datetime.now(timezone.utc)
    p = subscriber["preferences"]
    local = now.astimezone(ZoneInfo(p["timezone"]))
    hour, minute = map(int, p["notification_time"].split(":"))
    slot = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if local < slot:
        slot -= timedelta(days=1)
    joined = datetime.fromisoformat(subscriber["created_at"]).replace(
        tzinfo=timezone.utc
    )
    if slot.astimezone(timezone.utc) < joined:
        return None
    day = slot.strftime("%Y-%m-%d")
    return day if (subscriber.get("last_digest_date") or "") < day else None


class DigestService:
    def __init__(self, repo, config, mailer):
        self.repo, self.config, self.mailer = repo, config, mailer
        self.subscriptions = SubscriptionService(repo, config, mailer)
        self.templates = Environment(
            loader=FileSystemLoader(
                Path(__file__).resolve().parent.parent / "templates"
            ),
            autoescape=select_autoescape(["html", "xml"]),
        )

    def preview(self, subscriber_id):
        subscriber = self.repo.subscriber(subscriber_id)
        with self.repo.connection() as c:
            jobs = candidates(c, self.config, subscriber)
        return self.render(subscriber, jobs)

    def render(self, subscriber, jobs):
        date = datetime.now(ZoneInfo(subscriber["preferences"]["timezone"])).strftime(
            "%d %b %Y"
        )
        subject = f"AI Job Finder | {len(jobs)} New Job Opportunities | {date}"
        links = self.subscriptions.links(subscriber)
        body = self.templates.get_template("daily_job_digest.html").render(
            subscriber=subscriber, jobs=jobs, date=date, links=links
        )
        text = (
            f"Hello {subscriber['name']},\n\n{len(jobs)} new matching jobs · {date}\n\n"
        )
        for j in jobs:
            text += f"{j['title']} — {j['company_name']}\n"
            text += "\n".join(
                f"{label}: {j.get(key) or 'Not specified'}"
                for key, label in [
                    ("location", "Location"),
                    ("salary", "Salary"),
                    ("experience", "Experience"),
                    ("employment_type", "Employment"),
                    ("skills", "Skills"),
                    ("application_deadline", "Deadline"),
                ]
            )
            text += f"\nApply: {j['job_url']}\n\n"
        text += f"Manage preferences: {links['manage']}\nUnsubscribe: {links['unsubscribe']}"
        return {"subject": subject, "html": body, "text": text, "jobs": jobs}

    def claim(self, subscriber_id, scheduled=False):
        with self.repo.connection(write=True) as c:
            s = self.repo.subscriber(subscriber_id, c)
            if not s["is_active"] or not s["is_verified"]:
                return None
            slot = due_slot(s) if scheduled else None
            if scheduled and slot is None:
                return None
            if c.execute(
                "SELECT 1 FROM email_batches WHERE subscriber_id=? AND delivery_status IN ('PENDING','PROCESSING')",
                (subscriber_id,),
            ).fetchone():
                return None
            jobs = candidates(c, self.config, s)
            if slot:
                c.execute(
                    "UPDATE subscribers SET last_digest_date=? WHERE id=?",
                    (slot, subscriber_id),
                )
            if not jobs:
                return None
            now, batch_id = utcnow(), uuid4().hex
            message_id = f"<{batch_id}@{str(self.config.smtp_from).split('@')[-1]}>"
            c.execute(
                """INSERT INTO email_batches(id,subscriber_id,message_id,email_subject,total_jobs,delivery_status,scheduled_at,created_at,updated_at)
                VALUES (?,?,?,?,?,'PENDING',?,?,?)""",
                (
                    batch_id,
                    subscriber_id,
                    message_id,
                    "Job digest",
                    len(jobs),
                    now,
                    now,
                    now,
                ),
            )
            c.executemany(
                """INSERT INTO job_notification_history(subscriber_id,job_id,email_batch_id,delivery_status,created_at,updated_at)
                VALUES (?,?,?,'PENDING',?,?)""",
                [(subscriber_id, j["id"], batch_id, now, now) for j in jobs],
            )
            return batch_id

    def deliver(self, batch_id, retry=False):
        # Reserve before networking; a single worker may transition a batch to PROCESSING.
        rate_limit(self.repo, "smtp:all", self.config.emails_per_minute, 60)
        with self.repo.connection(write=True) as c:
            batch = c.execute(
                "SELECT * FROM email_batches WHERE id=?", (batch_id,)
            ).fetchone()
            if not batch or batch["delivery_status"] not in (
                ("FAILED",) if retry else ("PENDING",)
            ):
                return "SKIPPED"
            if retry and (
                not batch["retryable"]
                or batch["retry_count"] >= 3
                or (batch["next_retry_at"] or "9999") > utcnow()
            ):
                return "SKIPPED"
            subscriber = self.repo.subscriber(batch["subscriber_id"], c)
            rows = c.execute(
                """SELECT j.*, c.name company_name,
                (SELECT group_concat(skill, ', ') FROM job_skills WHERE job_id=j.id) skills
                FROM jobs j JOIN companies c ON c.id=j.company_id JOIN job_notification_history h ON h.job_id=j.id
                WHERE h.email_batch_id=? AND h.delivery_status IN ('PENDING','FAILED')""",
                (batch_id,),
            ).fetchall()
            jobs = [dict(r) for r in rows]
            # Revalidate immediately before transmission, including changed preferences and expiry.
            active_ids = {
                r[0]
                for r in c.execute(
                    """SELECT id FROM jobs WHERE is_active=1
                AND id IN (SELECT job_id FROM job_notification_history WHERE email_batch_id=?)
                AND first_seen_at >= datetime('now', ?)
                AND (posted_at IS NULL OR julianday(posted_at)>=julianday('now', ?))
                AND (application_deadline IS NULL OR julianday(CASE WHEN length(application_deadline)=10 THEN application_deadline || ' 23:59:59' ELSE application_deadline END)>=julianday('now'))""",
                    (
                        batch_id,
                        f"-{self.config.freshness_days} days",
                        f"-{self.config.freshness_days} days",
                    ),
                )
            }
            valid = (
                subscriber["is_active"]
                and subscriber["is_verified"]
                and jobs
                and all(
                    j["id"] in active_ids
                    and match_score(j, subscriber["preferences"]) is not None
                    for j in jobs
                )
            )
            if not valid:
                self._finish(
                    c,
                    batch_id,
                    "FAILED",
                    False,
                    "Subscription or job eligibility changed",
                    batch["retry_count"],
                )
                return "FAILED"
            rendered = self.render(subscriber, jobs)
            attempts = batch["retry_count"] + (1 if retry else 0)
            c.execute(
                "UPDATE email_batches SET delivery_status='PROCESSING',retry_count=?,email_subject=?,updated_at=? WHERE id=?",
                (attempts, rendered["subject"], utcnow(), batch_id),
            )
            c.execute(
                "UPDATE job_notification_history SET delivery_status='PROCESSING',attempt_count=attempt_count+1,last_attempt_at=?,updated_at=? WHERE email_batch_id=?",
                (utcnow(), utcnow(), batch_id),
            )
        try:
            outcome = self.mailer.send(
                subscriber["email"],
                rendered["subject"],
                rendered["text"],
                rendered["html"],
                batch["message_id"],
            )
        except Exception:
            # A custom transport throwing after dispatch has an uncertain outcome.
            from .email_service import DeliveryOutcome

            outcome = DeliveryOutcome(
                "UNKNOWN", False, "Transport raised an unclassified error"
            )
            log.error("Notification transport failed; batch outcome is UNKNOWN")
        with self.repo.connection(write=True) as c:
            self._finish(
                c, batch_id, outcome.status, outcome.retryable, outcome.error, attempts
            )
        return outcome.status

    def _finish(self, c, batch_id, status, retryable, error, retries):
        now = utcnow()
        retryable = status == "FAILED" and retryable and retries < 3
        next_retry = (
            (
                datetime.now(timezone.utc) + timedelta(minutes=RETRY_MINUTES[retries])
            ).strftime("%Y-%m-%d %H:%M:%S")
            if retryable
            else None
        )
        sent = now if status == "SENT" else None
        c.execute(
            """UPDATE email_batches SET delivery_status=?,retryable=?,next_retry_at=?,error_message=?,sent_at=?,updated_at=? WHERE id=?""",
            (status, int(retryable), next_retry, error or None, sent, now, batch_id),
        )
        c.execute(
            """UPDATE job_notification_history SET delivery_status=?,sent_at=?,error_message=?,updated_at=? WHERE email_batch_id=? AND delivery_status!='SENT'""",
            (status, sent, error or None, now, batch_id),
        )
        if sent:
            c.execute(
                "UPDATE subscribers SET last_notification_at=?,updated_at=? WHERE id=(SELECT subscriber_id FROM email_batches WHERE id=?)",
                (now, now, batch_id),
            )

    def recover(self):
        # Never resend a batch whose process vanished during SMTP DATA.
        with self.repo.connection(write=True) as c:
            rows = c.execute(
                "SELECT * FROM email_batches WHERE delivery_status='PROCESSING' AND updated_at<datetime('now','-10 minutes')"
            ).fetchall()
            for row in rows:
                self._finish(
                    c,
                    row["id"],
                    "UNKNOWN",
                    False,
                    "Worker stopped before recording an SMTP outcome",
                    row["retry_count"],
                )

    def run(self, scheduled=False, retries_only=False, subscriber_id=None):
        self.config.validate_service()
        self.recover()
        with self.repo.connection() as c:
            subs = [
                self.repo.subscriber(r[0], c)
                for r in c.execute(
                    "SELECT id FROM subscribers WHERE is_active=1 AND is_verified=1 AND (? IS NULL OR id=?)",
                    (subscriber_id, subscriber_id),
                )
            ]
            batches = [
                (r["id"], r["delivery_status"] == "FAILED")
                for r in c.execute(
                    """SELECT id,delivery_status FROM email_batches
                WHERE ((delivery_status='FAILED' AND retryable=1 AND next_retry_at<=? AND retry_count<3) OR delivery_status='PENDING')
                AND (? IS NULL OR subscriber_id=?) AND (?=0 OR delivery_status='FAILED')""",
                    (utcnow(), subscriber_id, subscriber_id, int(retries_only)),
                )
            ]
        selected = (
            [] if retries_only else [s for s in subs if not scheduled or due_slot(s)]
        )
        if scheduled and not batches and not selected:
            return {"status": "idle", "sent": 0, "failed": 0}
        with self.repo.connection(write=True) as c:
            execution = c.execute(
                "INSERT INTO scheduler_logs(execution_start,total_subscribers,execution_status) VALUES (?,?,'RUNNING')",
                (utcnow(), len(selected)),
            ).lastrowid
            duplicates = sum(
                c.execute(
                    "SELECT COUNT(*) FROM job_notification_history WHERE subscriber_id=? AND delivery_status='SENT'",
                    (s["id"],),
                ).fetchone()[0]
                for s in selected
            )
        sent = failed = notified = found = 0
        errors = False
        try:
            for s in selected:
                batch_id = self.claim(s["id"], scheduled)
                if batch_id:
                    batches.append((batch_id, False))
            for batch_id, retry in batches:
                try:
                    result = self.deliver(batch_id, retry)
                    if result == "SENT":
                        sent += 1
                        with self.repo.connection() as c:
                            notified += c.execute(
                                "SELECT total_jobs FROM email_batches WHERE id=?",
                                (batch_id,),
                            ).fetchone()[0]
                    elif result in ("FAILED", "UNKNOWN"):
                        failed += 1
                except ValueError:
                    # Throttle leaves PENDING / FAILED intact for the next scheduler tick.
                    errors = True
                    break
                except Exception:
                    errors = True
                    log.error(
                        "Notification batch processing failed; persisted state retained"
                    )
            with self.repo.connection() as c:
                found = sum(
                    c.execute(
                        "SELECT total_jobs FROM email_batches WHERE id=?", (bid,)
                    ).fetchone()[0]
                    for bid, _ in batches
                )
        except Exception:
            errors = True
            log.error("Notification execution failed; persisted state retained")
        finally:
            status = "PARTIAL" if errors or failed else "COMPLETED"
            with self.repo.connection(write=True) as c:
                c.execute(
                    """UPDATE scheduler_logs SET execution_end=?,total_jobs_found=?,total_emails_sent=?,total_emails_failed=?,total_jobs_notified=?,duplicates_prevented=?,execution_status=?,error_message=? WHERE id=?""",
                    (
                        utcnow(),
                        found,
                        sent,
                        failed,
                        notified,
                        duplicates,
                        status,
                        "Some work was deferred or failed; inspect batch status"
                        if errors
                        else None,
                        execution,
                    ),
                )
        return {
            "status": status,
            "sent": sent,
            "failed": failed,
            "jobs_notified": notified,
        }
