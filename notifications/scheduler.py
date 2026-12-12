import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler

from .repository import utcnow

log = logging.getLogger(__name__)


def recent(value, seconds=120):
    if not value:
        return False
    try:
        return datetime.now(timezone.utc) - datetime.fromisoformat(value).replace(
            tzinfo=timezone.utc
        ) < timedelta(seconds=seconds)
    except ValueError:
        return False


def scheduler_status(repo):
    running = (
        recent(repo.state("scheduler_heartbeat"))
        and repo.state("scheduler_enabled") != "0"
    )
    with repo.connection() as c:
        next_times = []
        for row in c.execute(
            "SELECT id FROM subscribers WHERE is_active=1 AND is_verified=1"
        ):
            s = repo.subscriber(row[0], c)
            p = s["preferences"]
            now = datetime.now(ZoneInfo(p["timezone"]))
            hour, minute = map(int, p["notification_time"].split(":"))
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            next_times.append(target.astimezone(timezone.utc).isoformat())
        retry = c.execute(
            "SELECT MIN(next_retry_at) FROM email_batches WHERE delivery_status='FAILED' AND retryable=1"
        ).fetchone()[0]
    logs = repo.logs(1)
    stats = repo.statistics()
    return {
        "running": running,
        "mcp_running": recent(repo.state("mcp_heartbeat")),
        "last_execution": logs[0] if logs else None,
        "next_scheduled_execution": min(next_times) if next_times else None,
        "next_retry": retry,
        "pending_jobs": stats["pending_notifications"],
        "failed_deliveries": stats["failed_emails"],
        "unknown_deliveries": stats["unknown_emails"],
    }


class NotificationScheduler:
    def __init__(self, digest):
        self.digest = digest
        self.repo = digest.repo
        self.scheduler = BackgroundScheduler(
            timezone="UTC",
            job_defaults={
                "coalesce": True,
                "max_instances": 1,
                "misfire_grace_time": 3600,
            },
        )

    def tick(self):
        try:
            self.repo.state("scheduler_heartbeat", utcnow())
            if self.repo.state("scheduler_enabled") != "0":
                self.digest.run(scheduled=True)
        except Exception:
            log.error("Scheduler execution failed; will try on the next tick")

    def start(self):
        self.scheduler.add_job(
            self.tick,
            "interval",
            seconds=60,
            id="daily-digests",
            next_run_time=datetime.now(timezone.utc),
        )
        self.scheduler.add_job(
            lambda: self.repo.state("scheduler_heartbeat", utcnow()),
            "interval",
            seconds=30,
            id="heartbeat",
        )
        self.scheduler.start()

    def stop(self):
        if self.scheduler.running:
            self.scheduler.shutdown(wait=True)
        self.repo.state("scheduler_heartbeat", "")
