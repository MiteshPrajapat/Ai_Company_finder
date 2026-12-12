import asyncio

from fastmcp import Client, FastMCP
from test_notifications import job, subscribe
from test_notifications import system as system

from notifications.mcp_tools import register_tools


def test_mcp_schemas_authorization_and_confirmation(system):
    async def exercise():
        s, token = subscribe(system)
        job(system)
        d = system[2]
        mcp = FastMCP("test-notifications", mask_error_details=True)
        register_tools(mcp, factory=lambda: d)
        async with Client(mcp) as client:
            names = {tool.name for tool in await client.list_tools()}
            assert {
                "get_latest_jobs",
                "subscribe_job_alerts",
                "unsubscribe_job_alerts",
                "update_job_preferences",
                "get_subscription_status",
                "get_unsent_jobs",
                "get_notification_history",
                "get_notification_statistics",
                "preview_daily_digest",
                "send_daily_job_digest",
                "retry_failed_notifications",
                "get_scheduler_status",
            } <= names
            result = await client.call_tool("get_latest_jobs", {"remote_only": True})
            assert result.data["count"] == 1
            invalid = await client.call_tool(
                "get_latest_jobs", {"limit": -1}, raise_on_error=False
            )
            assert invalid.is_error
            unauthorized = await client.call_tool(
                "get_notification_statistics",
                {"admin_token": "wrong"},
                raise_on_error=False,
            )
            assert unauthorized.is_error
            private = await client.call_tool(
                "get_subscription_status",
                {"management_token": "wrong"},
                raise_on_error=False,
            )
            assert private.is_error
            preview = await client.call_tool(
                "preview_daily_digest", {"management_token": token}
            )
            assert preview.data["jobs"][0]["title"] == "Python Developer"
            missing_confirmation = await client.call_tool(
                "send_daily_job_digest",
                {"admin_token": d.config.admin_token},
                raise_on_error=False,
            )
            assert missing_confirmation.is_error and not system[3].messages
            sent = await client.call_tool(
                "send_daily_job_digest",
                {
                    "admin_token": d.config.admin_token,
                    "confirm": True,
                    "subscriber_id": s["id"],
                },
            )
            assert sent.data["sent"] == 1
            history = await client.call_tool(
                "get_notification_history", {"management_token": token}
            )
            assert history.data["history"][0]["delivery_status"] == "SENT"

    asyncio.run(exercise())
