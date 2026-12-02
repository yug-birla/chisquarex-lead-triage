"""Wake the GitHub Actions worker when the API queues work (plan §5.10, PC-03).

- Debounced across all API instances through ``worker_signals``: only the caller whose
  conditional UPDATE wins calls GitHub, at most once per debounce window.
- The request carries only a fixed ``reason`` code, never lead data.
- A failure is logged and audited but never fails the user's request: the 5-minute schedule
  drains the queue anyway.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

import aiohttp

from app.observability.audit import write_audit
from app.persistence.db import Database

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
DISPATCH_TIMEOUT_S = 10.0
DEFAULT_DEBOUNCE_S = 15
# Fixed vocabulary: workflow inputs are visible in the Actions UI, so no free text.
DISPATCH_REASONS = frozenset({"lead_retry", "webhook_delivery", "batch_upload", "manual"})


class DispatchError(Exception):
    def __init__(self, code: str, status: int | None = None):
        super().__init__(code if status is None else f"{code} (HTTP {status})")
        self.code = code
        self.status = status


class DispatchClient(Protocol):
    async def dispatch(self, reason: str) -> None: ...


class GitHubDispatchClient:
    """``POST /repos/{owner}/{repo}/actions/workflows/{file}/dispatches`` (204 on success).

    The token is a fine-grained PAT scoped to this repository with Actions: write only.
    """

    def __init__(
        self,
        token: str,
        owner: str,
        repo: str,
        workflow_file: str,
        *,
        ref: str = "main",
        api_base: str = GITHUB_API,
        timeout_s: float = DISPATCH_TIMEOUT_S,
    ) -> None:
        self._token = token
        self._url = f"{api_base}/repos/{owner}/{repo}/actions/workflows/{workflow_file}/dispatches"
        self._ref = ref
        self._timeout = aiohttp.ClientTimeout(total=timeout_s)

    def build_request(self, reason: str) -> tuple[str, dict[str, str], dict]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "lead-triage-dispatch",
        }
        return self._url, headers, {"ref": self._ref, "inputs": {"reason": reason}}

    async def dispatch(self, reason: str) -> None:
        url, headers, body = self.build_request(reason)
        try:
            async with (
                aiohttp.ClientSession(timeout=self._timeout) as session,
                session.post(url, json=body, headers=headers, allow_redirects=False) as resp,
            ):
                if resp.status != 204:
                    raise DispatchError("GITHUB_REJECTED", resp.status)
        except (TimeoutError, aiohttp.ClientError) as exc:
            raise DispatchError(f"GITHUB_UNREACHABLE: {type(exc).__name__}") from exc


class WorkerDispatcher:
    def __init__(
        self,
        db: Database,
        client: DispatchClient | None,
        *,
        debounce_s: int = DEFAULT_DEBOUNCE_S,
    ) -> None:
        self._db = db
        self._client = client
        self._debounce_s = debounce_s
        self._tasks: set[asyncio.Task] = set()

    @property
    def enabled(self) -> bool:
        return self._client is not None

    async def request(self, reason: str) -> str:
        """Returns DISABLED, DEBOUNCED, DISPATCHED or FAILED. Never raises."""
        if reason not in DISPATCH_REASONS:
            raise ValueError(f"unknown dispatch reason {reason!r}")
        if self._client is None:
            return "DISABLED"
        try:
            async with self._db.connection() as conn:
                cur = await conn.execute(
                    "UPDATE app.worker_signals SET last_dispatch_at = now() WHERE id = 1"
                    " AND last_dispatch_at < now() - make_interval(secs => %s) RETURNING 1",
                    (self._debounce_s,),
                )
                if await cur.fetchone() is None:
                    return "DEBOUNCED"
            await self._client.dispatch(reason)
            outcome, error = "DISPATCHED", None
        except Exception as exc:
            outcome, error = "FAILED", getattr(exc, "code", type(exc).__name__)
            logger.warning("worker dispatch failed", extra={"error": error, "reason": reason})
        try:
            async with self._db.connection() as conn:
                await write_audit(
                    conn,
                    "WORKER_DISPATCH",
                    entity_type="worker",
                    outcome=outcome,
                    metadata={"reason": reason, "error": error},
                )
        except Exception:
            logger.warning("could not audit worker dispatch", exc_info=True)
        return outcome

    def request_in_background(self, reason: str) -> None:
        """Fire and forget, so the user's request never waits on GitHub."""
        if self._client is None:
            return
        task = asyncio.create_task(self.request(reason))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def aclose(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)


def build_dispatcher(settings, db: Database) -> WorkerDispatcher:
    client = None
    if settings.worker_dispatch_active:
        client = GitHubDispatchClient(
            settings.github_dispatch_token.get_secret_value(),
            settings.github_owner,
            settings.github_repo,
            settings.github_workflow_file,
        )
    return WorkerDispatcher(db, client, debounce_s=settings.worker_dispatch_debounce_s)
