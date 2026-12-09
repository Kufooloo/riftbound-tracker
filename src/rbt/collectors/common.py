"""Shared storage for collected posts and their alias-matched candidate mentions."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from ..text import AliasIndex


@dataclass
class Post:
    source: str
    external_id: str
    text: str
    created_at: dt.datetime
    url: str | None = None
    author_id: str | None = None
    parent_id: str | None = None
    title: str | None = None
    lang: str | None = None
    likes: int | None = None
    reposts: int | None = None
    replies: int | None = None
    views: int | None = None
    matched_query: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


def load_alias_index(conn: psycopg.Connection) -> AliasIndex:
    return AliasIndex(conn.execute("SELECT alias, entity_id FROM entity_alias"))


def save_posts(conn: psycopg.Connection, posts: list[Post], index: AliasIndex) -> int:
    """Insert new posts (or refresh engagement counts) and record alias candidate mentions.
    Returns the number of posts that were new."""
    new = 0
    for p in posts:
        row = conn.execute(
            """
            INSERT INTO post (source, external_id, parent_id, url, author_id, title, text, lang,
                              created_at, likes, reposts, replies, views, matched_query, raw)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (source, external_id) DO UPDATE SET
                likes = EXCLUDED.likes, reposts = EXCLUDED.reposts,
                replies = EXCLUDED.replies, views = EXCLUDED.views
            RETURNING id, (xmax = 0) AS inserted
            """,
            (p.source, p.external_id, p.parent_id, p.url, p.author_id, p.title, p.text, p.lang,
             p.created_at, p.likes, p.reposts, p.replies, p.views, p.matched_query, Jsonb(p.raw)),
        ).fetchone()
        post_id, inserted = row
        if not inserted:
            continue
        new += 1
        haystack = f"{p.title or ''}\n{p.text}"
        entity_ids = {eid for ids in index.find(haystack).values() for eid in ids}
        for eid in entity_ids:
            conn.execute(
                "INSERT INTO mention (post_id, entity_id, method) VALUES (%s, %s, 'alias') "
                "ON CONFLICT DO NOTHING",
                (post_id, eid),
            )
    return new


def upsert_author(conn: psycopg.Connection, source: str, author_id: str, handle: str | None,
                  display: str | None, followers: int | None) -> None:
    conn.execute(
        """
        INSERT INTO author (source, author_id, handle, display, followers, updated_at)
        VALUES (%s, %s, %s, %s, %s, now())
        ON CONFLICT (source, author_id) DO UPDATE SET
            handle = EXCLUDED.handle, display = EXCLUDED.display,
            followers = COALESCE(EXCLUDED.followers, author.followers), updated_at = now()
        """,
        (source, author_id, handle, display, followers),
    )


def parse_time(value: str) -> dt.datetime:
    stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.timezone.utc)
