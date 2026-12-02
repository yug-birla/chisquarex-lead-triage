"""Lead Intake & Triage Pipeline backend (modular monolith, AD-02)."""

import asyncio
import sys

__version__ = "0.1.0"

# psycopg's async driver cannot run on Windows' default ProactorEventLoop. Deployed targets
# (Render, GitHub runners) are Linux; this only affects local Windows development and tests.
if sys.platform == "win32":  # pragma: no cover - platform specific
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
