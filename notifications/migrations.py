"""Additive migrations: existing jobs and delivery history are never deleted."""

from .identity import fingerprint


def migrate(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS notification_migrations (version INTEGER PRIMARY KEY)"
    )
    if conn.execute("SELECT 1 FROM notification_migrations WHERE version=1").fetchone():
        return
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
        for name, kind in {
            "external_job_id": "TEXT",
            "job_fingerprint": "TEXT",
            "posted_at": "TEXT",
            "first_seen_at": "TEXT",
            "application_deadline": "TEXT",
            "salary_min": "REAL",
            "salary_currency": "TEXT",
        }.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {kind}")
        conn.execute(
            "UPDATE jobs SET first_seen_at=COALESCE(created_at, datetime('now')), posted_at=CASE WHEN julianday(posted_date) IS NOT NULL THEN datetime(posted_date) ELSE NULL END WHERE first_seen_at IS NULL"
        )
        for row in conn.execute(
            "SELECT * FROM jobs WHERE job_fingerprint IS NULL"
        ).fetchall():
            conn.execute(
                "UPDATE jobs SET job_fingerprint=? WHERE id=?",
                (fingerprint(dict(row)), row["id"]),
            )
        statements = [
            "CREATE INDEX IF NOT EXISTS idx_jobs_fingerprint ON jobs(job_fingerprint)",
            "CREATE INDEX IF NOT EXISTS idx_jobs_freshness ON jobs(is_active, first_seen_at)",
            """CREATE TABLE IF NOT EXISTS subscribers (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                preferences TEXT NOT NULL, is_verified INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 0, token_version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_notification_at TEXT,
                last_digest_date TEXT, verification_requested_at TEXT, consent_at TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS email_batches (
                id TEXT PRIMARY KEY, subscriber_id INTEGER NOT NULL REFERENCES subscribers(id),
                message_id TEXT NOT NULL UNIQUE, email_subject TEXT NOT NULL, total_jobs INTEGER NOT NULL,
                delivery_status TEXT NOT NULL CHECK(delivery_status IN ('PENDING','PROCESSING','SENT','FAILED','UNKNOWN')),
                scheduled_at TEXT NOT NULL, sent_at TEXT, retry_count INTEGER NOT NULL DEFAULT 0,
                retryable INTEGER NOT NULL DEFAULT 0, next_retry_at TEXT, error_message TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS job_notification_history (
                id INTEGER PRIMARY KEY, subscriber_id INTEGER NOT NULL REFERENCES subscribers(id),
                job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE RESTRICT,
                email_batch_id TEXT NOT NULL REFERENCES email_batches(id),
                delivery_status TEXT NOT NULL CHECK(delivery_status IN ('PENDING','PROCESSING','SENT','FAILED','UNKNOWN')),
                attempt_count INTEGER NOT NULL DEFAULT 0, last_attempt_at TEXT, sent_at TEXT,
                error_message TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                UNIQUE(subscriber_id, job_id))""",
            "CREATE INDEX IF NOT EXISTS idx_notification_batch ON job_notification_history(email_batch_id)",
            "CREATE INDEX IF NOT EXISTS idx_notification_status ON job_notification_history(subscriber_id, delivery_status)",
            "CREATE INDEX IF NOT EXISTS idx_batch_retry ON email_batches(delivery_status, next_retry_at)",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_subscriber_inflight ON email_batches(subscriber_id) WHERE delivery_status IN ('PENDING','PROCESSING')",
            """CREATE TABLE IF NOT EXISTS scheduler_logs (
                id INTEGER PRIMARY KEY, execution_start TEXT NOT NULL, execution_end TEXT,
                total_jobs_found INTEGER NOT NULL DEFAULT 0, total_subscribers INTEGER NOT NULL DEFAULT 0,
                total_emails_sent INTEGER NOT NULL DEFAULT 0, total_emails_failed INTEGER NOT NULL DEFAULT 0,
                total_jobs_notified INTEGER NOT NULL DEFAULT 0, duplicates_prevented INTEGER NOT NULL DEFAULT 0,
                execution_status TEXT NOT NULL, error_message TEXT)""",
            "CREATE TABLE IF NOT EXISTS service_state (name TEXT PRIMARY KEY, value TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS notification_rate_limits (scope TEXT PRIMARY KEY, window INTEGER NOT NULL, count INTEGER NOT NULL)",
            "CREATE TABLE IF NOT EXISTS service_leases (name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at TEXT NOT NULL)",
        ]
        for sql in statements:
            conn.execute(sql)
        conn.execute("INSERT OR IGNORE INTO notification_migrations VALUES (1)")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
