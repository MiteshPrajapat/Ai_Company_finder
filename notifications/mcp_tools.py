from typing import Annotated

from pydantic import EmailStr, Field

from .bootstrap import build
from .job_matcher import candidates
from .repository import utcnow
from .scheduler import scheduler_status
from .schemas import Preferences, Subscription
from .security import rate_limit, require_admin


def register_tools(mcp, factory=build):
    @mcp.tool()
    def get_latest_jobs(
        limit: Annotated[int, Field(ge=1, le=100)] = 30,
        job_role: str = "",
        location: str = "",
        skills: list[str] | None = None,
        employment_type: str = "",
        remote_only: bool = False,
        hours: Annotated[int, Field(ge=1, le=8760)] = 24,
    ) -> dict:
        """Retrieve active, nonexpired jobs from the shared database without scraping or sending email."""
        d = factory()
        prefs = Preferences(
            preferred_job_roles=[job_role] if job_role else [],
            preferred_locations=[location] if location else [],
            preferred_skills=skills or [],
            employment_type=employment_type,
            remote_preference="remote" if remote_only else "any",
        )
        s = {"preferences": prefs.model_dump(), "last_notification_at": utcnow()}
        with d.repo.connection() as c:
            jobs = candidates(c, d.config, s, limit=limit, unsent=False, hours=hours)
        return {"jobs": jobs, "count": len(jobs)}

    @mcp.tool()
    def subscribe_job_alerts(subscription: Subscription) -> dict:
        """Request job alerts with explicit consent. Sends one ownership verification email; activation requires its link."""
        d = factory()
        data = subscription.model_dump()
        if "notification_time" not in subscription.model_fields_set:
            data["notification_time"] = d.config.default_time
        if "timezone" not in subscription.model_fields_set:
            data["timezone"] = d.config.default_timezone
        return d.subscriptions.subscribe(Subscription(**data))

    @mcp.tool()
    def resend_subscription_verification(email: EmailStr) -> dict:
        """Request a rate-limited replacement verification email; does not reveal whether an address is subscribed."""
        return factory().subscriptions.resend_verification(email)

    @mcp.tool()
    def verify_job_subscription(verification_token: str) -> dict:
        """Confirm ownership using the token received in the subscriber's inbox; returns a private management token."""
        return factory().subscriptions.verify(verification_token)

    @mcp.tool()
    def unsubscribe_job_alerts(management_token: str) -> dict:
        """Deactivate only the subscription authorized by this private management token."""
        return factory().subscriptions.unsubscribe(management_token)

    @mcp.tool()
    def update_job_preferences(management_token: str, preferences: Preferences) -> dict:
        """Replace the authorized subscriber's preferences, including local notification time and timezone."""
        return factory().subscriptions.update(management_token, preferences)

    @mcp.tool()
    def get_subscription_status(management_token: str) -> dict:
        """Return the authorized subscriber's status and preferences. A subscriber ID alone grants no access."""
        s = factory().subscriptions.authorize(management_token)
        return {
            k: s[k]
            for k in (
                "id",
                "name",
                "email",
                "is_active",
                "is_verified",
                "preferences",
                "last_notification_at",
            )
        }

    @mcp.tool()
    def get_unsent_jobs(management_token: str) -> dict:
        """Return the authorized subscriber's eligible new jobs; excludes all reserved or previously attempted jobs."""
        d = factory()
        s = d.subscriptions.authorize(management_token)
        with d.repo.connection() as c:
            return {"jobs": candidates(c, d.config, s)}

    @mcp.tool()
    def get_notification_history(
        management_token: str, limit: Annotated[int, Field(ge=1, le=500)] = 100
    ) -> dict:
        """Retrieve only the authorized subscriber's persistent delivery history and batch IDs."""
        d = factory()
        s = d.subscriptions.authorize(management_token)
        return {"history": d.repo.history(s["id"], limit)}

    @mcp.tool()
    def get_notification_statistics(admin_token: str) -> dict:
        """Administrator-only aggregate delivery statistics; includes failed and uncertain batches."""
        d = factory()
        require_admin(d.config, admin_token)
        return d.repo.statistics()

    @mcp.tool()
    def preview_daily_digest(management_token: str) -> dict:
        """Render the authorized subscriber's next digest without sending or reserving any job."""
        d = factory()
        s = d.subscriptions.authorize(management_token)
        return d.preview(s["id"])

    @mcp.tool()
    def send_daily_job_digest(
        admin_token: str,
        confirm: bool = False,
        subscriber_id: Annotated[int, Field(ge=1)] | None = None,
    ) -> dict:
        """Send actual digest emails. Requires administrator authorization AND explicit user confirmation (confirm=true)."""
        d = factory()
        require_admin(d.config, admin_token)
        if not confirm:
            raise ValueError(
                "Explicit confirmation is required before external email delivery."
            )
        rate_limit(d.repo, "manual:dispatch", 10)
        return d.run(subscriber_id=subscriber_id)

    @mcp.tool()
    def retry_failed_notifications(admin_token: str, confirm: bool = False) -> dict:
        """Retry due temporary failures only, after explicit confirmation. SENT, UNKNOWN, permanent failures and exhausted retries are excluded."""
        d = factory()
        require_admin(d.config, admin_token)
        if not confirm:
            raise ValueError(
                "Explicit confirmation is required before external email delivery."
            )
        rate_limit(d.repo, "manual:dispatch", 10)
        return d.run(retries_only=True)

    @mcp.tool()
    def get_scheduler_status(admin_token: str) -> dict:
        """Administrator-only scheduler heartbeat, next schedule, last execution, pending jobs and failures."""
        d = factory()
        require_admin(d.config, admin_token)
        return scheduler_status(d.repo)
