"""Wiring of the processing services. Production uses real providers and live lookups only."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from app.config import Settings
from app.enrichment.coordinator import EnrichmentCoordinator
from app.enrichment.email_domain import DnsPythonMxResolver
from app.jobs.queue import process_identity
from app.llm.factory import build_gateway
from app.llm.state import PostgresCredentialStateStore
from app.llm.transport import AiohttpJsonPoster
from app.orchestration.pipeline import PipelineOrchestrator
from app.persistence.db import Database
from app.security.http_client import ENRICHMENT_POLICY, SecureHttpClient
from app.security.ratelimit import SlidingWindowLimiter


@dataclass
class PipelineServices:
    db: Database
    orchestrator: PipelineOrchestrator
    owner: str
    sync_slots: asyncio.Semaphore
    ingest_per_ip: SlidingWindowLimiter
    ingest_global: SlidingWindowLimiter
    closers: list[Callable[[], Awaitable[None]]] = field(default_factory=list)

    async def aclose(self) -> None:
        for close in self.closers:
            await close()


def make_services(
    settings: Settings,
    db: Database,
    orchestrator: PipelineOrchestrator,
    closers: list[Callable[[], Awaitable[None]]] | None = None,
) -> PipelineServices:
    return PipelineServices(
        db=db,
        orchestrator=orchestrator,
        owner=process_identity("api"),
        sync_slots=asyncio.Semaphore(settings.sync_pipeline_concurrency),
        ingest_per_ip=SlidingWindowLimiter(settings.ingest_rate_per_minute, 60),
        ingest_global=SlidingWindowLimiter(settings.ingest_rate_global_per_hour, 3600),
        closers=closers or [],
    )


async def build_production_services(settings: Settings, db: Database) -> PipelineServices:
    poster = AiohttpJsonPoster()
    gateway = build_gateway(settings, PostgresCredentialStateStore(db), poster)
    http_client = SecureHttpClient(ENRICHMENT_POLICY)
    coordinator = EnrichmentCoordinator(
        DnsPythonMxResolver(nameservers=settings.dns_nameserver_list or None), http_client
    )
    orchestrator = PipelineOrchestrator(db, gateway, coordinator)
    return make_services(settings, db, orchestrator, [poster.close, http_client.close])
