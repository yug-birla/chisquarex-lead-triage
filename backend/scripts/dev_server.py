"""Local development server.

On Windows, uvicorn creates a ProactorEventLoop before importing the app, which psycopg's
async driver cannot use. This entrypoint creates the event loop itself (selector loop on
Windows) and runs uvicorn inside it. Deployed containers use scripts/start.sh on Linux.

Usage: python scripts/dev_server.py  (PORT env var, default 8000)
"""

import asyncio
import os
import sys

import uvicorn

if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    config = uvicorn.Config(
        "app.main:app",
        host="127.0.0.1",
        port=int(os.environ.get("PORT", "8000")),
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
        access_log=False,
    )
    asyncio.run(uvicorn.Server(config).serve())
