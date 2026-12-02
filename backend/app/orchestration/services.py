"""Wiring of the processing services. Production uses real providers and live lookups only."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.config import Settings
from app.enrichment.coordinator import EnrichmentCoordinator
from app.enrichment.email_domain import DnsPythonMxResolver
from app.jobs.dispatch import WorkerDispatcher, build_dispatcher
from app.jobs.queue import process_identity
from app.llm.factory import build_gateway
from app.llm.state import PostgresCredentialStateStore
from app.llm.transport import AiohttpJsonPoster
from app.orchestration.pipeline import PipelineOrchestrator
from app.persistence.db import Database
from app.security.http_client import ENRICHMENT_POLICY, WEBHOOK_POLICY, SecureHttpClient
from app.security.ratelimit import SlidingWindowLimiter
from app.webhooks.delivery import USER_AGENT, WebhookDeliveryService


@dataclass
class PipelineServices:
    db: Database
    orchestrator: PipelineOrchestrator
    owner: str
    sync_slots: asyncio.Semaphore
    ingest_per_ip: SlidingWindowLimiter
    ingest_global: SlidingWindowLimiter
    batch_per_ip: SlidingWindowLimiter
    dispatcher: WorkerDispatcher
    webhooks: WebhookDeliveryService
    settings_put_per_ip: SlidingWindowLimiter
    settings_bad_secret_per_ip: SlidingWindowLimiter
    webhook_retry_per_ip: SlidingWindowLimiter
    review_per_ip: SlidingWindowLimiter
    # Resolver for validating a destination when it is saved (None = system DNS). Delivery
    # always re-resolves and re-validates through the Secure HTTP Client.
    webhook_resolver: Any = None
    closers: list[Callable[[], Awaitable[None]]] = field(default_factory=list)

    async def aclose(self) -> None:
        await self.dispatcher.aclose()
        for close in self.closers:
            await close()


def make_services(
    settings: Settings,
    db: Database,
    orchestrator: PipelineOrchestrator,
    closers: list[Callable[[], Awaitable[None]]] | None = None,
    dispatcher: WorkerDispatcher | None = None,
    webhooks: WebhookDeliveryService | None = None,
    webhook_resolver: Any = None,
) -> PipelineServices:
    closers = list(closers or [])
    if webhooks is None:
        webhooks, close = build_webhook_service(db)
        closers.append(close)
    return PipelineServices(
        db=db,
        orchestrator=orchestrator,
        owner=process_identity("api"),
        sync_slots=asyncio.Semaphore(settings.sync_pipeline_concurrency),
        ingest_per_ip=SlidingWindowLimiter(settings.ingest_rate_per_minute, 60),
        ingest_global=SlidingWindowLimiter(settings.ingest_rate_global_per_hour, 3600),
        batch_per_ip=SlidingWindowLimiter(
            settings.batch_uploads_per_window, settings.batch_upload_window_s
        ),
        dispatcher=dispatcher or build_dispatcher(settings, db),
        webhooks=webhooks,
        settings_put_per_ip=SlidingWindowLimiter(settings.webhook_settings_per_minute, 60),
        settings_bad_secret_per_ip=SlidingWindowLimiter(
            settings.operator_secret_failures_per_window, settings.operator_secret_window_s
        ),
        webhook_retry_per_ip=SlidingWindowLimiter(settings.webhook_retry_per_minute, 60),
        review_per_ip=SlidingWindowLimiter(settings.review_per_minute, 60),
        webhook_resolver=webhook_resolver,
        closers=closers,
    )


def build_webhook_service(
    db: Database, sender=None
) -> tuple[WebhookDeliveryService, Callable[[], Awaitable[None]]]:
    """Production webhook delivery: Secure HTTP Client with the webhook policy (AD-28)."""
    client = sender or SecureHttpClient(WEBHOOK_POLICY, user_agent=USER_AGENT, max_connections=5)
    close = getattr(client, "close", None)

    async def _close() -> None:
        if close is not None:
            await close()

    return WebhookDeliveryService(db, client), _close


def build_production_orchestrator(
    settings: Settings, db: Database
) -> tuple[PipelineOrchestrator, list[Callable[[], Awaitable[None]]]]:
    """Real providers and live lookups. Shared by the API and the worker (AD-18)."""
    poster = AiohttpJsonPoster()
    gateway = build_gateway(settings, PostgresCredentialStateStore(db), poster)
    http_client = SecureHttpClient(ENRICHMENT_POLICY)
    coordinator = EnrichmentCoordinator(
        DnsPythonMxResolver(nameservers=settings.dns_nameserver_list or None), http_client
    )
    return PipelineOrchestrator(db, gateway, coordinator), [poster.close, http_client.close]


async def build_production_services(settings: Settings, db: Database) -> PipelineServices:
    orchestrator, closers = build_production_orchestrator(settings, db)
    return make_services(settings, db, orchestrator, closers)
