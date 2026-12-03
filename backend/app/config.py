"""Runtime configuration from environment variables (plan §15).

Secrets are ``SecretStr`` so they never appear in reprs, logs or validation errors.
The same settings schema serves the API and the worker (blueprint §18.4).
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import PrivateAttr, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.persistence.dburl import validate_database_url

AppEnv = Literal["dev", "test", "prod"]
AppRole = Literal["api", "worker"]
DEV_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")


def parse_origin(value: str, *, require_https: bool) -> str:
    """Validate one exact browser origin (``scheme://host[:port]``) and return it normalized.

    Rejects wildcards, credentials, paths, queries, fragments and anything that is not a bare
    origin, so the CORS allowlist can only ever contain exact origins (no pattern matching:
    arbitrary preview deployments such as ``<hash>.<project>.pages.dev`` are never allowed
    unless listed exactly).
    """
    raw = value.strip()
    if not raw or "*" in raw or any(c.isspace() for c in raw):
        raise ValueError(f"invalid frontend origin: {raw!r}")
    parts = urlsplit(raw)
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"invalid frontend origin: {raw!r}") from exc
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or "@" in parts.netloc
    ):
        raise ValueError(f"invalid frontend origin: {raw!r}")
    if require_https and parts.scheme != "https":
        raise ValueError(f"frontend origin must use https:// in production: {raw!r}")
    host = parts.hostname.lower()
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")


MIN_OPERATOR_SECRET_CHARS = 32
DEFAULT_PROD_DB_ROLE = "app_runtime"
FORBIDDEN_DB_ROLES = frozenset({"postgres", "supabase_admin", "service_role", "app_backend"})
# Repo-root .env for local development; absent (and ignored) in containers and CI.
REPO_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


class Settings(BaseSettings):
    # hide_input_in_errors: a failed startup must never print raw secrets into logs.
    model_config = SettingsConfigDict(
        env_file=(REPO_ENV_FILE, ".env"),
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    app_env: AppEnv = "dev"
    # The worker shares this schema but needs neither the operator secret nor CORS.
    app_role: AppRole = "api"
    log_level: str = "INFO"
    frontend_origin: str = "http://localhost:5173"
    # Comma-separated exact-origin allowlist (e.g. the evaluation and SaaS Pages origins).
    # When set it replaces FRONTEND_ORIGIN; FRONTEND_ORIGIN stays supported for single-origin
    # and local setups.
    frontend_origins: str | None = None
    _allowed_origins: tuple[str, ...] = PrivateAttr(default=())

    # Database: deployed processes must use the Supavisor session pooler (C-4).
    database_url: SecretStr | None = None
    # Restricted runtime login (M14.1): a LOGIN role that inherits the NOLOGIN group
    # app_backend from migration 0001. Enforced in prod (default app_runtime); in dev/test it is
    # enforced only when set, because the integration tests connect as the migration owner.
    db_runtime_role: str | None = None
    db_pool_max_size: int = 5
    db_connect_timeout_s: float = 5.0
    ready_timeout_s: float = 3.0

    # Supabase Auth (M15): tokens are verified against <SUPABASE_URL>/auth/v1 JWKS.
    supabase_url: str | None = None
    auth_jwt_audience: str = "authenticated"

    # Public evaluation mode (M15.1): anonymous requests are served from the single
    # provisioned workspace of kind 'evaluation' (migration 0004). Off = anonymous gets 401.
    public_evaluation_mode: bool = False
    # Overall cap on anonymous /api requests per client IP (endpoint limits still apply).
    public_requests_per_minute: int = 120

    # LLM providers (server-side only). Either GEMINI_API_KEYS="alias:key[,alias:key]" or
    # indexed GEMINI_API_KEY_1.._3. PC-04: only the first credential is used unless the owner
    # attests that the keys belong to separately entitled projects
    # (GEMINI_MULTI_PROJECT_KEYS=true); keys of one project share a quota.
    gemini_api_keys: SecretStr | None = None
    gemini_api_key_1: SecretStr | None = None
    gemini_api_key_2: SecretStr | None = None
    gemini_api_key_3: SecretStr | None = None
    gemini_multi_project_keys: bool = False
    # Defaults verified against the live model lists on 2026-12-02 (docs/DEPLOYMENT_LOG.md).
    gemini_model: str | None = "gemini-3.5-flash-lite"
    # Groq limits apply per organization, so one key is used (GROQ_API_KEY).
    groq_api_key: SecretStr | None = None
    groq_model: str | None = "openai/gpt-oss-120b"
    groq_reasoning_effort: str | None = "low"  # gpt-oss is a reasoning model
    gemini_rpm: float = 8.0  # ~80 % of the free-tier limit observed in AI Studio (DG-5)
    groq_rpm: float = 20.0
    gemini_thinking_budget: int | None = None  # only for models that support thinkingConfig
    llm_call_timeout_s: float = 15.0
    llm_sync_budget_s: float = 30.0
    llm_worker_budget_s: float = 60.0

    # Webhook configuration mutation (AD-29).
    operator_secret: SecretStr | None = None
    webhook_settings_per_minute: int = 5  # PUT /api/settings/webhook per IP (plan §5.6)
    operator_secret_failures_per_window: int = 5  # failed secret checks per IP...
    operator_secret_window_s: int = 900  # ...per 15 minutes, then 429
    webhook_retry_per_minute: int = 10  # POST /api/leads/{id}/webhook/retry per IP
    review_per_minute: int = 30  # POST /api/leads/{id}/review per IP (plan §5.6)

    # Worker dispatch (PC-03: fine-grained PAT, Actions: write only).
    github_dispatch_token: SecretStr | None = None
    github_owner: str | None = None
    github_repo: str | None = None
    github_workflow_file: str = "queue-worker.yml"
    # None = on in prod only, so local runs never call GitHub unless explicitly enabled.
    worker_dispatch_enabled: bool | None = None
    worker_dispatch_debounce_s: int = 15

    # Queue worker (plan §5.3, §5.4).
    worker_lead_concurrency: int = 4
    worker_webhook_concurrency: int = 3
    worker_max_runtime_s: float = 600.0
    worker_drain_reserve_s: float = 90.0  # stop claiming this long before the budget ends
    worker_idle_exit_s: float = 20.0
    worker_due_horizon_s: float = 60.0
    worker_poll_interval_s: float = 2.0
    worker_heartbeat_s: float = 30.0

    @property
    def worker_dispatch_active(self) -> bool:
        enabled = (
            self.worker_dispatch_enabled
            if self.worker_dispatch_enabled is not None
            else self.app_env == "prod"
        )
        return bool(
            enabled and self.github_dispatch_token and self.github_owner and self.github_repo
        )

    # Enrichment DNS: empty = system resolvers; e.g. "1.1.1.1,8.8.8.8" to pin public resolvers.
    dns_nameservers: str = ""

    @property
    def dns_nameserver_list(self) -> list[str]:
        return [n.strip() for n in self.dns_nameservers.split(",") if n.strip()]

    # Synchronous ingestion (plan §5.3, §5.6).
    sync_pipeline_concurrency: int = 4
    duplicate_wait_s: float = 25.0
    ingest_rate_per_minute: int = 20
    ingest_rate_global_per_hour: int = 300
    batch_uploads_per_window: int = 5  # POST /api/batches per IP (plan §5.6)
    batch_upload_window_s: int = 600

    # SSE batch progress (plan §8, §5.6).
    sse_poll_interval_s: float = 1.0
    sse_heartbeat_s: float = 15.0
    sse_max_lifetime_s: float = 600.0
    sse_max_streams_per_ip: int = 3
    sse_max_streams_global: int = 20

    # Request limits (plan §5.7, §5.2).
    max_json_body_bytes: int = 64 * 1024
    max_upload_bytes: int = 1024 * 1024

    @field_validator("gemini_model", "groq_model", "groq_reasoning_effort", mode="before")
    @classmethod
    def _blank_model_means_default(cls, value, info):
        # CI systems pass a missing secret/variable as "", which must not disable a provider
        # or override the verified default model (M14.1 worker-config alignment).
        if isinstance(value, str) and not value.strip():
            return cls.model_fields[info.field_name].default
        return value

    @field_validator(
        "gemini_api_keys", "gemini_api_key_1", "gemini_api_key_2", "gemini_api_key_3",
        "groq_api_key", "database_url", "operator_secret", "github_dispatch_token",
        "db_runtime_role", "supabase_url", "frontend_origins", mode="before",
    )  # fmt: skip
    @classmethod
    def _blank_means_unset(cls, value):
        # An empty GEMINI_API_KEYS would otherwise shadow GEMINI_API_KEY_1.._3.
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _validate(self) -> Settings:
        if self.expected_db_role in FORBIDDEN_DB_ROLES:
            raise ValueError("DB_RUNTIME_ROLE must name the restricted runtime login role")
        # Malformed or wildcard origins are rejected in every environment (https: see below).
        self._allowed_origins = self._parse_origins(require_https=False)
        if self.database_url is not None:
            validate_database_url(self.database_url.get_secret_value(), self.app_env)
        if self.app_env == "prod":
            required = (
                ("database_url",)
                if self.app_role == "worker"
                else ("database_url", "operator_secret", "supabase_url")
            )
            missing = [name for name in required if getattr(self, name) is None]
            if missing:
                raise ValueError(f"missing required production settings: {', '.join(missing)}")
            if self.app_role == "worker":
                return self
            if len(self.operator_secret.get_secret_value()) < MIN_OPERATOR_SECRET_CHARS:
                raise ValueError(
                    f"OPERATOR_SECRET must be at least {MIN_OPERATOR_SECRET_CHARS} characters"
                )
            # The production API only answers browsers on exact https origins. (The worker
            # returned above: it serves no browser and needs no frontend origin.)
            self._allowed_origins = self._parse_origins(require_https=True)
            if not self.supabase_url.startswith("https://"):
                raise ValueError("SUPABASE_URL must be an https:// URL in production")
        return self

    def _parse_origins(self, *, require_https: bool) -> tuple[str, ...]:
        source, raw = (
            ("FRONTEND_ORIGINS", self.frontend_origins.split(","))
            if self.frontend_origins
            else ("FRONTEND_ORIGIN", [self.frontend_origin])
        )
        entries = [entry for entry in raw if entry.strip()]
        if not entries:
            raise ValueError(f"{source} must list at least one origin")
        origins: list[str] = []
        for entry in entries:
            try:
                origin = parse_origin(entry, require_https=require_https)
            except ValueError as exc:
                raise ValueError(f"{source}: {exc}") from exc
            if origin not in origins:
                origins.append(origin)
        return tuple(origins)

    @property
    def expected_db_role(self) -> str | None:
        if self.db_runtime_role:
            return self.db_runtime_role.strip()
        return DEFAULT_PROD_DB_ROLE if self.app_env == "prod" else None

    @property
    def cors_origins(self) -> list[str]:
        origins = list(self._allowed_origins)
        if self.app_env != "prod":
            origins.extend(o for o in DEV_ORIGINS if o not in origins)
        return origins

    def gemini_credentials(self) -> list[tuple[str, SecretStr]]:
        """Parse ``alias:key`` entries; an entry without an alias gets ``key<n>``."""
        if self.gemini_api_keys is None:
            indexed = [
                (f"gemini-{n}", key)
                for n, key in (
                    (1, self.gemini_api_key_1),
                    (2, self.gemini_api_key_2),
                    (3, self.gemini_api_key_3),
                )
                if key is not None and key.get_secret_value().strip()
            ]
            return indexed if self.gemini_multi_project_keys else indexed[:1]
        credentials: list[tuple[str, SecretStr]] = []
        raw = self.gemini_api_keys.get_secret_value()
        for index, entry in enumerate(e.strip() for e in raw.split(",")):
            if not entry:
                continue
            alias, sep, key = entry.partition(":")
            if not sep:
                alias, key = f"key{index + 1}", entry
            credentials.append((alias.strip(), SecretStr(key.strip())))
        return credentials if self.gemini_multi_project_keys else credentials[:1]

    @property
    def llm_configured(self) -> bool:
        return bool(self.gemini_credentials() and self.gemini_model) or bool(
            self.groq_api_key and self.groq_model
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
