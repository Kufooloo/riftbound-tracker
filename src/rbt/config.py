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
    timezone: str = field(default_factory=lambda: os.environ.get("TZ", "UTC"))


def load() -> Settings:
    return Settings()
