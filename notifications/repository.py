import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class NotificationRepository:
    def __init__(self, path):
        self.path = str(path)

    @contextmanager
    def connection(self, write=False):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def subscriber(self, subscriber_id, conn=None):
        if conn is None:
            with self.connection() as c:
                return self.subscriber(subscriber_id, c)
        row = conn.execute(
            "SELECT * FROM subscribers WHERE id=?", (subscriber_id,)
        ).fetchone()
        if not row:
            raise ValueError("Subscription not found.")
        result = dict(row)
        result["preferences"] = json.loads(result["preferences"])
        return result

    def statistics(self):
        with self.connection() as c:
            stats = dict(
                c.execute("""SELECT COUNT(*) total_subscribers,
                COALESCE(SUM(is_active=1 AND is_verified=1),0) active_subscribers FROM subscribers""").fetchone()
            )
            for name, table, condition in [
                ("emails_sent", "email_batches", "delivery_status='SENT'"),
                ("failed_emails", "email_batches", "delivery_status='FAILED'"),
                ("unknown_emails", "email_batches", "delivery_status='UNKNOWN'"),
                (
                    "pending_notifications",
                    "job_notification_history",
                    "delivery_status IN ('PENDING','PROCESSING')",
                ),
                ("jobs_notified", "job_notification_history", "delivery_status='SENT'"),
            ]:
                stats[name] = c.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {condition}"
                ).fetchone()[0]
            stats["duplicates_prevented"] = c.execute(
                "SELECT COALESCE(SUM(duplicates_prevented),0) FROM scheduler_logs"
            ).fetchone()[0]
            return stats

    def history(self, subscriber_id=None, limit=100):
        with self.connection() as c:
            return [
                dict(r)
                for r in c.execute(
                    """SELECT h.*, j.title, c.name company_name
                FROM job_notification_history h JOIN jobs j ON j.id=h.job_id
                JOIN companies c ON c.id=j.company_id
                WHERE (? IS NULL OR h.subscriber_id=?) ORDER BY h.id DESC LIMIT ?""",
                    (subscriber_id, subscriber_id, min(max(limit, 1), 500)),
                )
            ]

    def logs(self, limit=100):
        with self.connection() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM scheduler_logs ORDER BY id DESC LIMIT ?", (limit,)
                )
            ]

    def state(self, name, value=None):
        with self.connection(write=value is not None) as c:
            if value is not None:
                c.execute(
                    "INSERT INTO service_state VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                    (name, value),
                )
            row = c.execute(
                "SELECT value FROM service_state WHERE name=?", (name,)
            ).fetchone()
            return row[0] if row else None
