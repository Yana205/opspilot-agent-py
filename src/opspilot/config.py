"""Runtime settings, read from environment variables (and a local .env file)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

Provider = Literal["gemini", "anthropic", "mock"]


class Settings(BaseSettings):
    """All configuration in one typed object. Field names map to upper case env vars."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Which model backend to use. Empty means: pick from the keys that are set.
    llm_provider: Provider | None = None
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-flash-latest"
    # Tried in order when the primary model keeps failing (comma separated).
    gemini_fallback_models: str = "gemini-3.8-flash,gemini-flash-lite-latest"
    anthropic_api_key: SecretStr | None = None
    anthropic_model: str = "claude-haiku-5-5"
    anthropic_fallback_models: str = ""
    llm_temperature: float = 0.0
    llm_timeout_seconds: float = 60.0
    # Retry policy for rate limits (HTTP 429) and provider side errors.
    llm_max_attempts: int = Field(default=4, ge=1)
    llm_backoff_seconds: float = Field(default=2.0, ge=0)
    llm_max_backoff_seconds: float = Field(default=30.0, ge=0)
    # A provider may answer a 429 with "retry in N seconds". Up to this long we wait, beyond it we fall back.
    llm_max_wait_seconds: float = Field(default=90.0, ge=0)
    # After a model used up its attempts it is skipped for this long (circuit breaker).
    llm_cooldown_seconds: float = Field(default=60.0, ge=0)

    # Budgets. The graph enforces these in code, the model cannot raise them.
    max_llm_calls: int = Field(default=40, ge=1)  # hard cap on model calls in one run
    max_investigation_rounds: int = Field(default=2, ge=1)  # rounds the supervisor may ask for
    max_investigator_turns: int = Field(default=4, ge=1)  # model turns per investigator per round
    max_tool_calls_per_round: int = Field(default=8, ge=1)  # tool calls per investigator per round
    max_report_attempts: int = Field(default=2, ge=1)  # report drafts before it ships flagged

    # Where paused runs are stored. "sqlite" survives a process restart.
    checkpointer: Literal["memory", "sqlite"] = "memory"
    sqlite_path: str = "opspilot-checkpoints.sqlite"

    # Service options.
    api_token: SecretStr | None = None
    allow_auto_approve: bool = True
    log_level: str = "INFO"
    otel_enabled: bool = False
    otel_exporter: Literal["otlp", "console"] = "otlp"

    @property
    def provider(self) -> Provider:
        """The provider actually used: explicit choice, else whichever key exists, else mock."""
        if self.llm_provider is not None:
            return self.llm_provider
        if self.gemini_api_key is not None:
            return "gemini"
        if self.anthropic_api_key is not None:
            return "anthropic"
        return "mock"

    @property
    def model_chain(self) -> list[str]:
        """Model names to try in order: the primary first, then the fallbacks."""
        if self.provider == "gemini":
            names = [self.gemini_model, *self.gemini_fallback_models.split(",")]
        elif self.provider == "anthropic":
            names = [self.anthropic_model, *self.anthropic_fallback_models.split(",")]
        else:
            names = ["mock"]
        return [name.strip() for name in names if name.strip()]
