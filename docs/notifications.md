# Job notifications and MCP

The root project is the active application. The nested `AI_job_finder/` directory is an older copy and is not used by the new service. Existing scraping, enrichment, resumes, and applications remain available.

## Install and run

Use Python 3.11 or newer from the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

Set `DATABASE_PATH` to an **absolute path** shared by the scraper, desktop, scheduler, and MCP processes on that host. Configure SMTP credentials and generate two independent secrets with `python -c "import secrets; print(secrets.token_urlsafe(48))"`. Store them in `NOTIFY_SIGNING_SECRET` and `NOTIFY_ADMIN_TOKEN`. Do not commit `.env` or paste credentials into logs. Port 587 uses mandatory STARTTLS; port 465 requires `SMTP_SSL=true`. Certificate verification is enabled.

Back up the existing SQLite database before migration. Use SQLite's online backup API if another process is writing; copying only the `.db` file while WAL is active can omit recent changes:

```powershell
.\.venv\Scripts\python.exe -c "import sqlite3; src=sqlite3.connect('data/job_finder.db'); dst=sqlite3.connect('data/job_finder.backup.db'); src.backup(dst); dst.close(); src.close()"
.\.venv\Scripts\python.exe -m notifications --migrate
.\.venv\Scripts\python.exe -m notifications
```

The first command with `--migrate` sends no email. Migrations add columns, tables, indexes, and a version marker. They preserve job IDs and all delivery history. Original `title`, `job_url`, `description`, `posted_date`, company relations, skills, and source relations are reused instead of duplicated. Subscriber preferences are validated as one JSON document in `subscribers.preferences`.

The scheduler starts immediately with the service and checks due subscriptions every minute. The default is **08:00 Asia/Kolkata**. New default settings affect new subscriptions; existing subscribers keep their own time and timezone. Closing the desktop app does not stop a service launched through the dashboard. Stopping the computer does stop a locally hosted service.

Open the desktop with `.\.venv\Scripts\python.exe main.py`, then choose **Job notifications**. Add a subscriber with consent, confirm ownership using the inbox link, and edit preferences as needed. New subscriptions cannot activate without verification. Email link GET requests are read-only; activation and unsubscribe require an explicit form submission, so email scanners do not change subscriptions.

The dashboard supports service start/stop, subscriber search, preferences and notification time, read-only digest previews, test email, confirmed manual digests, retrying temporary failures, delivery history, and execution logs. All notification database and network actions run in Qt worker threads. Test emails are connection checks and do not mark jobs as delivered.

## Delivery guarantees and limits

`UNIQUE(subscriber_id, job_id)` and SQLite `BEGIN IMMEDIATE` transactions protect reservation. A partial unique index permits at most one pending/processing batch per subscriber. Fingerprints use source IDs, canonical URLs, or normalized company/title/location information. URL tracking parameters do not create new jobs. First discovery and job identity do not change when content changes. Existing physical duplicate rows are retained to preserve references, but notification selection suppresses matching identities.

| State | Meaning | Automatic behavior |
| --- | --- | --- |
| PENDING | Reserved; SMTP has not started | Resume after restart |
| PROCESSING | Worker is attempting delivery | Other workers skip it |
| SENT | SMTP returned positive DATA acceptance | Never resend automatically |
| FAILED | Definite rejection or pre-DATA connection failure | Retry only temporary failures |
| UNKNOWN | SMTP may have accepted the message | Never retry automatically |

Temporary failures wait 5, 15, and 30 minutes; three retries are allowed after the first attempt. All retries retain the batch's Message-ID. PROCESSING batches abandoned for ten minutes become UNKNOWN. A crash after SMTP acceptance but before SQLite commit is therefore quarantined instead of blindly resent. SMTP acceptance means the provider accepted the message, not that it reached the inbox. SMTP cannot guarantee exactly-once delivery. Reconcile uncertain batches manually with provider logs using the batch Message-ID; no automatic reconciliation capability is claimed.

Delivery history is the source of truth. Initial lookback is anchored to enrollment (default 24 hours), so downtime does not slide the initial window forward. Existing subscribers catch up on active unsent jobs within the freshness window (default 30 days). Scheduled local dates persist in SQLite, including no-match days, and are checked on restart. A missed run sends one current digest, not a separate email for every missed day. Safe PENDING batches and due retries are processed independently of today's scheduled digest.

Matching is deterministic: any requested role/location, all requested skills, exact normalized employment type, experience text, work arrangement, and freshness. AI availability does not affect delivery. Salary filtering requires an explicit **annual** `salary_min` and matching `salary_currency`; unstructured salaries, unknown pay periods, or unspecified currencies cannot qualify. No missing salary or publication date is invented. A mixed batch whose jobs become invalid or whose preferences change before retry is canceled as a permanent FAILED batch; it is not silently rewritten or automatically resent.

`duplicates_prevented` reports cumulative prior SENT history exclusions considered across executions, not a count of unique jobs. The dashboard labels this as “prior deliveries excluded.” All stored delivery timestamps are UTC; schedules use IANA timezones.

## MCP

Use [mcp_notifications_config.json](../mcp_notifications_config.json) as the stdio client configuration, adjusting paths. Start the scheduler separately; MCP alone does not run the scheduler. The notification server's heartbeat appears in the desktop dashboard while its client session is connected.

`notification_mcp.py` exposes job lookup, subscription and verification, preferences, unsubscribe, unsent jobs, delivery history, previews, statistics, manual digests, retries, and scheduler status. Each tool has an input schema and structured output. Private subscriber tools require a signed management token obtained through inbox verification. Administrative tools require `NOTIFY_ADMIN_TOKEN`. Manual digest and retry tools also require `confirm=true` following explicit user confirmation. Ownership tokens are scoped, expiring, versioned, and revoked on unsubscribe. Registration and delivery are rate limited in SQLite.

The original `mcp_server.py` also registers notification tools and retains its desktop scraping/outreach capabilities. Its older local desktop tools have broad local privileges; use the dedicated notification entry point for notification access and keep both on stdio. Do not publish the legacy server as an unauthenticated network service. Treat MCP inputs containing bearer tokens as sensitive in client logs.

## Deploy on a server

For a Linux host, create a dedicated `jobfinder` user, install the project at `/opt/ai-job-finder`, create its virtual environment, and configure `.env` with an absolute database path. Adapt [deploy/job-notifications.service](../deploy/job-notifications.service), install it under `/etc/systemd/system/`, then enable it:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now job-notifications
sudo systemctl status job-notifications
```

For Docker, set `NOTIFY_PUBLIC_URL=https://jobs.example.com` in `.env`, then:

```sh
docker compose up --build -d
docker compose logs --tail=100 notifications
```

The compose service uses persistent named volumes, binds HTTP only on host loopback, and restarts automatically. Put an HTTPS reverse proxy in front of port 8765 for verification, preferences, unsubscribe, and job ingestion. Disable query-string access logging at the proxy because ownership links contain bearer tokens. Do not expose the development WSGI listener directly to the internet; apply connection/body-size limits at the proxy. Keep `.env` readable only by the service user. Named volumes must be backed up separately before deployment upgrades. Run one scheduler per database; the per-subscriber reservation rules also protect against accidental concurrent workers.

For local Windows use, run the module in a terminal or use the dashboard. To survive logout/reboot, configure Windows Task Scheduler to run the absolute `.venv\Scripts\python.exe` path with arguments `-m notifications`, the project working directory, “run whether user is logged on or not,” startup trigger, restart-on-failure, and “do not start a new instance.” Configure these in the deployment account; the application does not create OS startup tasks automatically.

Cloud hosts and VPS machines continue delivering with the desktop closed or personal computer off, **provided that the service remains running and new jobs reach its database**. The container does not include a browser scraper or run a scraping schedule. Existing jobs are available immediately; ongoing discovery still requires the existing scraper to run locally or on the server.

## Share current job data

On one host, use the same absolute `DATABASE_PATH`. Do not put a WAL database on a network filesystem or copy it over the service's live database.

For a scraper on a different machine, configure `NOTIFY_SYNC_URL` to the HTTPS notification host and `NOTIFY_SYNC_TOKEN` to that host's admin token **on the scraper machine only**. Completed desktop searches automatically push changed job records. You can also run:

```powershell
.\.venv\Scripts\python.exe -m notifications.push
```

The `/api/jobs` endpoint requires bearer authentication, accepts validated batches of at most 100 jobs, and synchronizes only job/company information. Stable source IDs and discovery times survive synchronization; repeat pushes update records rather than resetting notification history. A persistent cursor advances only after all batches succeed, so failures retry on the next push. The destination database's subscriber history is never overwritten. Changing the destination URL starts a new export cursor. Configure a scraper job on the server if new discovery must continue while the personal computer is off.

## Health and validation

```powershell
.\.venv\Scripts\python.exe -m notifications --health
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check --select F821,F811,F823 . --exclude AI_job_finder --exclude .venv
```

`GET /health` returns only a boolean and checks the persisted scheduler heartbeat. The admin-only scheduler tool provides more detail. `scheduler_logs`, `email_batches`, and `job_notification_history` retain execution and delivery records. SMTP errors are reduced to stage/code information; server responses, recipient addresses, credentials, and tokens are not logged by the notification service. Use `logs/notifications.log` for desktop-launched service startup failures.

Automated tests use temporary databases and fake SMTP. Do not enable real SMTP in test fixtures. Docker builds, provider acceptance/deliverability, public DNS/TLS, and OS service startup require deployment-specific validation.

Implementation references: [APScheduler 3.x scheduling and misfires](https://apscheduler.readthedocs.io/en/3.x/userguide.html), [FastMCP tool schemas](https://gofastmcp.com/docs/servers/tools).
