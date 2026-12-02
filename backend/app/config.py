"""Runtime configuration from environment variables (plan §15).

Secrets are ``SecretStr`` so they never appear in reprs, logs or validation errors.
The same settings schema serves the API and the worker (blueprint §18.4).
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.persistence.dburl import validate_database_url

AppEnv = Literal["dev", "test", "prod"]
DEV_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")
MIN_OPERATOR_SECRET_CHARS = 32


class Settings(BaseSettings):
    # hide_input_in_errors: a failed startup must never print raw secrets into logs.
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", frozen=True, hide_input_in_errors=True
    )

    app_env: AppEnv = "dev"
    log_level: str = "INFO"
    frontend_origin: str = "http://localhost:5173"

    # Database: deployed processes must use the Supavisor session pooler (C-4).
    database_url: SecretStr | None = None
    db_pool_max_size: int = 5
    db_connect_timeout_s: float = 5.0
    ready_timeout_s: float = 3.0

    # LLM providers (server-side only). GEMINI_API_KEYS: "alias:key[,alias:key]" (PC-04).
    gemini_api_keys: SecretStr | None = None
    gemini_model: str | None = None
    groq_api_key: SecretStr | None = None
    groq_model: str | None = None
    gemini_rpm: float = 8.0  # ~80 % of the free-tier limit observed in AI Studio (DG-5)
    groq_rpm: float = 20.0
    gemini_thinking_budget: int | None = None  # only for models that support thinkingConfig
    llm_call_timeout_s: float = 15.0
    llm_sync_budget_s: float = 30.0
    llm_worker_budget_s: float = 60.0

    # Webhook configuration mutation (AD-29).
    operator_secret: SecretStr | None = None

    # Worker dispatch (PC-03: fine-grained PAT, Actions: write only).
    github_dispatch_token: SecretStr | None = None
    github_owner: str | None = None
    github_repo: str | None = None
    github_workflow_file: str = "queue-worker.yml"

    # Request limits (plan §5.7, §5.2).
    max_json_body_bytes: int = 64 * 1024
    max_upload_bytes: int = 1024 * 1024

    @model_validator(mode="after")
    def _validate(self) -> Settings:
        if self.database_url is not None:
            validate_database_url(self.database_url.get_secret_value(), self.app_env)
        if self.app_env == "prod":
            missing = [
                name for name in ("database_url", "operator_secret") if getattr(self, name) is None
            ]
            if missing:
                raise ValueError(f"missing required production settings: {', '.join(missing)}")
            if len(self.operator_secret.get_secret_value()) < MIN_OPERATOR_SECRET_CHARS:
                raise ValueError(
                    f"OPERATOR_SECRET must be at least {MIN_OPERATOR_SECRET_CHARS} characters"
                )
            if not self.frontend_origin.startswith("https://"):
                raise ValueError("FRONTEND_ORIGIN must be an https:// origin in production")
        return self

    @property
    def cors_origins(self) -> list[str]:
        origins = [self.frontend_origin.rstrip("/")]
        if self.app_env != "prod":
            origins.extend(o for o in DEV_ORIGINS if o not in origins)
        return origins

    def gemini_credentials(self) -> list[tuple[str, SecretStr]]:
        """Parse ``alias:key`` entries; an entry without an alias gets ``key<n>``."""
        if self.gemini_api_keys is None:
            return []
        credentials: list[tuple[str, SecretStr]] = []
        raw = self.gemini_api_keys.get_secret_value()
        for index, entry in enumerate(e.strip() for e in raw.split(",")):
            if not entry:
                continue
            alias, sep, key = entry.partition(":")
            if not sep:
                alias, key = f"key{index + 1}", entry
            credentials.append((alias.strip(), SecretStr(key.strip())))
        return credentials

    @property
    def llm_configured(self) -> bool:
        return bool(self.gemini_credentials() and self.gemini_model) or bool(
            self.groq_api_key and self.groq_model
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
