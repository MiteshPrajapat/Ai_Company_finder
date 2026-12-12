"""Least-privilege notification MCP entry point; stdio transport only."""

import asyncio
from contextlib import asynccontextmanager, suppress

from fastmcp import FastMCP

from notifications.bootstrap import build
from notifications.mcp_tools import register_tools
from notifications.repository import utcnow


@asynccontextmanager
async def lifespan(server):
    digest = build()

    async def heartbeat():
        while True:
            digest.repo.state("mcp_heartbeat", utcnow())
            await asyncio.sleep(30)

    task = asyncio.create_task(heartbeat())
    try:
        yield {}
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        digest.repo.state("mcp_heartbeat", "")


mcp = FastMCP("JobFinderNotifications", lifespan=lifespan, mask_error_details=True)
register_tools(mcp)

if __name__ == "__main__":
    mcp.run(transport="stdio", show_banner=False)
