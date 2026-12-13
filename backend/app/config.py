import json
from typing import List

from pydantic import field_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql://finanzzwerg:finanzzwerg@localhost:5432/finanzzwerg"
    SECRET_KEY: str = "dev-secret-key-change-in-production"
    CORS_ORIGINS: List[str] = ["http://localhost:5173", "http://localhost:3000"]
    UPLOAD_DIR: str = "/app/uploads"
    MAX_UPLOAD_SIZE_MB: int = 25
    ACCESS_TOKEN_EXPIRE_DAYS: int = 30

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors_origins(cls, v: object) -> object:
        if isinstance(v, str):
            try:
                return json.loads(v)
            except json.JSONDecodeError:
                return [o.strip() for o in v.split(",") if o.strip()]
        return v

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


settings = Settings()

# Limits for the self-directed writes of an agent token. A token's `limits`
# override them key by key; an explicit null removes that limit on purpose.
AGENT_LIMITS: dict = {
    "max_bulk": 500,  # transactions in one bulk action
    "budget_max_change_pct": 20,  # percent of the old budget, per action
    "budget_max_change_abs": "200.00",  # or this absolute amount per action
    "daily_writes": 2000,  # audited write rows per token and day
    "allow_delete": False,  # DELETE on transactions, categories, rules, budgets
}
# Requests an agent token may make per minute; above that it answers 429 with Retry-After.
AGENT_RATE_LIMIT_PER_MINUTE = 120
