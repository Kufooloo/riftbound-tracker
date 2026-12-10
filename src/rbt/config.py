"""Settings read from environment variables (see .env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _list(name: str, default: str) -> list[str]:
    raw = os.environ.get(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    database_url: str = field(
        default_factory=lambda: os.environ.get(
            "DATABASE_URL", "postgresql://rbt:rbt@localhost:5432/rbt"
        )
    )
    user_agent: str = field(
        default_factory=lambda: os.environ.get("USER_AGENT", "riftbound-tracker/0.1")
    )
    tcgcsv_category_name: str = field(
        default_factory=lambda: os.environ.get("TCGCSV_CATEGORY_NAME", "Riftbound")
    )
    tcgcsv_category_id: int | None = field(
        default_factory=lambda: int(v) if (v := os.environ.get("TCGCSV_CATEGORY_ID")) else None
    )
    bluesky_queries: list[str] = field(
        default_factory=lambda: _list("BLUESKY_QUERIES", "riftbound,#riftbound,riftboundtcg")
    )
    bluesky_handle: str | None = field(default_factory=lambda: os.environ.get("BLUESKY_HANDLE") or None)
    bluesky_app_password: str | None = field(
        default_factory=lambda: os.environ.get("BLUESKY_APP_PASSWORD") or None
    )
    youtube_api_key: str | None = field(default_factory=lambda: os.environ.get("YOUTUBE_API_KEY") or None)
    youtube_queries: list[str] = field(
        default_factory=lambda: _list("YOUTUBE_QUERIES", "riftbound")
    )
    youtube_comment_days: int = field(
        default_factory=lambda: int(os.environ.get("YOUTUBE_COMMENT_DAYS", "3"))
    )
    topdeck_api_key: str | None = field(default_factory=lambda: os.environ.get("TOPDECK_API_KEY") or None)
    topdeck_formats: list[str] = field(
        default_factory=lambda: _list("TOPDECK_FORMATS", "Constructed")
    )
    anthropic_api_key: str | None = field(default_factory=lambda: os.environ.get("ANTHROPIC_API_KEY") or None)
    llm_model: str = field(default_factory=lambda: os.environ.get("LLM_MODEL", "claude-haiku-5-5"))
    llm_batch_size: int = field(default_factory=lambda: int(os.environ.get("LLM_BATCH_SIZE", "25")))
    llm_max_posts_per_run: int = field(default_factory=lambda: int(os.environ.get("LLM_MAX_POSTS_PER_RUN", "300")))
    llm_daily_post_limit: int = field(default_factory=lambda: int(os.environ.get("LLM_DAILY_POST_LIMIT", "3000")))
    discord_webhook_url: str | None = field(default_factory=lambda: os.environ.get("DISCORD_WEBHOOK_URL") or None)
    dashboard_url: str | None = field(default_factory=lambda: os.environ.get("DASHBOARD_URL") or None)
    alert_buzz_z: float = field(default_factory=lambda: float(os.environ.get("ALERT_BUZZ_Z", "2.5")))
    alert_new_tech_decks: int = field(default_factory=lambda: int(os.environ.get("ALERT_NEW_TECH_DECKS", "3")))
    alert_sell_pct: float = field(default_factory=lambda: float(os.environ.get("ALERT_SELL_PCT", "0.30")))
    alert_cooldown_days: int = field(default_factory=lambda: int(os.environ.get("ALERT_COOLDOWN_DAYS", "3")))
    alert_min_price: float = field(default_factory=lambda: float(os.environ.get("ALERT_MIN_PRICE", "1.0")))
    timezone: str = field(default_factory=lambda: os.environ.get("TZ", "UTC"))


def load() -> Settings:
    return Settings()
