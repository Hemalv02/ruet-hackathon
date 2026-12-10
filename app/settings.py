from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import AnyHttpUrl, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        dotenv_filtering="match_prefix",
        extra="forbid",
        hide_input_in_errors=True,
    )

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    capture_exchanges: bool = True
    exchange_capture_bodies: bool = False
    exchange_log_path: Path = Path("data/exchanges.jsonl")
    exchange_log_max_bytes: int = Field(default=10 * 1024 * 1024, ge=4096)
    exchange_log_backups: int = Field(default=3, ge=1, le=20)
    decide_auth_token: SecretStr = SecretStr("")
    decide_max_body_bytes: int = Field(default=1024 * 1024, gt=0)
    decide_body_timeout_seconds: float = Field(default=2.0, gt=0, le=7.0, allow_inf_nan=False)
    decide_max_in_flight: int = Field(default=2000, gt=0)
    anthropic_api_key: SecretStr = SecretStr("")
    anthropic_rule_translation_enabled: bool = False
    anthropic_spend_limit_usd: Decimal = Field(default=Decimal("20"), ge=0, le=1_000_000, allow_inf_nan=False)
    anthropic_budget_path: Path = Path("data/anthropic_budget.sqlite3")
    anthropic_requests_per_minute: int = Field(default=120, ge=1)
    anthropic_requests_per_day: int = Field(default=1000, ge=1)
    anthropic_tokens_per_minute: int = Field(default=600_000, ge=1)
    openai_api_key: SecretStr = SecretStr("")
    openai_rule_translation_enabled: bool = False
    openai_model: str = Field(default="gpt-6.2-sol", min_length=1)
    openai_base_url: AnyHttpUrl = AnyHttpUrl("https://api.openai.com/v1")
    openai_timeout_seconds: float = Field(default=30, gt=0, allow_inf_nan=False)
    openai_requests_per_minute: int = Field(default=3, ge=1)
    openai_requests_per_day: int = Field(default=50, ge=1)
    openai_tokens_per_minute: int = Field(default=10_000, ge=1)
    openai_max_output_tokens: int = Field(default=4096, ge=16, le=128_000)
    openai_spend_limit_usd: Decimal = Field(default=Decimal("10"), ge=0, le=1_000_000, allow_inf_nan=False)
    openai_budget_path: Path = Path("data/openai_budget.sqlite3")
    rule_fast_model: str = Field(default="gpt-6.2-sol", min_length=1)
    rule_fast_effort: Literal["none", "minimal", "low", "medium", "high"] = "medium"
    rule_batch_effort: Literal["none", "minimal", "low", "medium", "high"] = "low"
    rule_strong_model: str = Field(default="gpt-6.2-astra", min_length=1)
    rule_strong_effort: Literal["none", "minimal", "low", "medium", "high"] = "medium"
    rule_fast_samples: int = Field(default=1, ge=0, le=5)
    rule_strong_samples: int = Field(default=2, ge=1, le=5)
    rule_max_strong_calls: int = Field(default=4, ge=1, le=10)
    rule_deadline_seconds: float = Field(default=6.0, gt=0, allow_inf_nan=False)
    rule_max_pending: int = Field(default=512, ge=1)
    rule_batching: bool = True
    rule_max_concurrency: int = Field(default=128, ge=1)
    rule_cache_path: Path = Path("data/rule_cache.jsonl")
    compile_wait_seconds: float = Field(default=6.0, ge=0, le=7.5, allow_inf_nan=False)
    response_deadline_seconds: float = Field(default=7.5, gt=0, le=7.9, allow_inf_nan=False)
    session_db_path: Path = Path("data/sessions.sqlite3")
    session_db_max_bytes: int = Field(default=512 * 1024 * 1024, ge=1024 * 1024)
    session_active_idle_seconds: float = Field(default=259200, gt=0, allow_inf_nan=False)
    session_completed_retention_seconds: float = Field(default=172800, gt=0, allow_inf_nan=False)
    session_max_active: int = Field(default=1024, ge=1)
    session_max_completed: int = Field(default=4096, ge=1)
    session_max_events: int = Field(default=25000, ge=2)
