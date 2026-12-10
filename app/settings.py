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
    exchange_log_path: Path = Path("data/exchanges.jsonl")
    openai_api_key: SecretStr = SecretStr("")
    openai_model: str = Field(default="gpt-6.2-sol", min_length=1)
    openai_base_url: AnyHttpUrl = AnyHttpUrl("https://api.openai.com/v1")
    openai_timeout_seconds: float = Field(default=30, gt=0, allow_inf_nan=False)
    rule_fast_model: str = Field(default="gpt-6.2-sol", min_length=1)
    rule_fast_effort: Literal["none", "minimal", "low", "medium", "high"] = "medium"
    rule_strong_model: str = Field(default="gpt-6.2-astra", min_length=1)
    rule_strong_effort: Literal["none", "minimal", "low", "medium", "high"] = "medium"
    rule_fast_samples: int = Field(default=3, ge=0, le=5)
    rule_strong_samples: int = Field(default=2, ge=1, le=5)
    rule_max_strong_calls: int = Field(default=4, ge=1, le=10)
    rule_deadline_seconds: float = Field(default=60, gt=0, allow_inf_nan=False)
    rule_cache_path: Path = Path("data/rule_cache.jsonl")
    compile_wait_seconds: float = Field(default=6.0, ge=0, le=7.5, allow_inf_nan=False)
    response_deadline_seconds: float = Field(default=7.5, gt=0, le=7.9, allow_inf_nan=False)
