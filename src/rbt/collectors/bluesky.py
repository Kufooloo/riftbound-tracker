"""Bluesky collector using the public app.bsky.feed.searchPosts endpoint.

Works without an account. If BLUESKY_HANDLE and BLUESKY_APP_PASSWORD are set, requests are
authenticated through bsky.social, which is steadier when the public AppView sheds load.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Iterator

import psycopg

from ..db import get_state, set_state, tracked_run
from ..http import Http
from ..text import AliasIndex, is_relevant
from .common import Post, load_alias_index, parse_time, save_posts, upsert_author

log = logging.getLogger(__name__)

PUBLIC = "https://public.api.bsky.app/xrpc"
APPVIEW = "https://api.bsky.app/xrpc"
NEEDS_LOGIN = (
    "Bluesky refused unauthenticated search (HTTP 403). Create an app password in Bluesky "
    "(Settings > Privacy and security > App passwords) and set BLUESKY_HANDLE and "
    "BLUESKY_APP_PASSWORD in .env, then restart the collector."
)
PDS = "https://bsky.social/xrpc"
MAX_PAGES = 10          # up to 1,000 posts per query per run
PROFILE_BATCH = 25      # getProfiles limit
FIRST_RUN_LOOKBACK = dt.timedelta(days=7)


class BlueskyAuthRequired(RuntimeError):
    pass


class Bluesky:
    def __init__(self, http: Http, handle: str | None = None, app_password: str | None = None) -> None:
        self.http = http
        self.base = PUBLIC
        self.fallbacks = [APPVIEW]   # tried in turn if the public host refuses unauthenticated search
        self.headers: dict[str, str] = {}
        if handle and app_password:
            self.fallbacks = []
            session = http.request("POST", f"{PDS}/com.atproto.server.createSession",
                                   json={"identifier": handle, "password": app_password})
            session.raise_for_status()
            self.headers = {"Authorization": f"Bearer {session.json()['accessJwt']}"}
            self.base = PDS

    def _get(self, method: str, params) -> dict:
        while True:
            resp = self.http.request("GET", f"{self.base}/{method}", params=params, headers=self.headers)
            if resp.status_code in (401, 403) and not self.headers:
                if self.fallbacks:
                    log.warning("Bluesky %s refused by %s, trying %s", method, self.base, self.fallbacks[0])
                    self.base = self.fallbacks.pop(0)
                    continue
                raise BlueskyAuthRequired(NEEDS_LOGIN)
            resp.raise_for_status()
            return resp.json()

    def search(self, query: str, since: dt.datetime) -> Iterator[dict]:
        cursor = None
        for _ in range(MAX_PAGES):
            params = {"q": query, "sort": "latest", "limit": 100,
                      "since": since.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")}
            if cursor:
                params["cursor"] = cursor
            data = self._get("app.bsky.feed.searchPosts", params)
            yield from data.get("posts") or []
            cursor = data.get("cursor")
            if not cursor or not data.get("posts"):
                return

    def profiles(self, dids: list[str]) -> list[dict]:
        out: list[dict] = []
        for i in range(0, len(dids), PROFILE_BATCH):
            data = self._get("app.bsky.actor.getProfiles",
                             [("actors", d) for d in dids[i:i + PROFILE_BATCH]])
            out.extend(data.get("profiles") or [])
        return out


def post_url(handle: str, uri: str) -> str:
    # at://did:plc:xyz/app.bsky.feed.post/3abc -> https://bsky.app/profile/<handle>/post/3abc
    return f"https://bsky.app/profile/{handle}/post/{uri.rsplit('/', 1)[-1]}"


def to_post(item: dict, query: str) -> Post:
    record = item.get("record") or {}
    author = item.get("author") or {}
    langs = record.get("langs") or []
    return Post(
        source="bluesky",
        external_id=item["uri"],
        text=record.get("text") or "",
        created_at=parse_time(record.get("createdAt") or item["indexedAt"]),
        url=post_url(author.get("handle") or author.get("did", ""), item["uri"]),
        author_id=author.get("did"),
        lang=langs[0] if langs else None,
        likes=item.get("likeCount"),
        reposts=(item.get("repostCount") or 0) + (item.get("quoteCount") or 0),
        replies=item.get("replyCount"),
        matched_query=query,
        raw=item,
    )


def collect(conn: psycopg.Connection, http: Http, queries: list[str],
            handle: str | None = None, app_password: str | None = None) -> int:
    with tracked_run(conn, "bluesky") as run:
        client = Bluesky(http, handle, app_password)
        index: AliasIndex = load_alias_index(conn)
        authors: dict[str, dict] = {}
        for query in queries:
            key = f"bluesky.since.{query}"
            since_raw = get_state(conn, key)
            since = parse_time(since_raw) if since_raw else dt.datetime.now(dt.timezone.utc) - FIRST_RUN_LOOKBACK
            newest = since
            posts: list[Post] = []
            for item in client.search(query, since):
                post = to_post(item, query)
                newest = max(newest, post.created_at)
                if not is_relevant(post.text, index):
                    continue
                posts.append(post)
                if post.author_id:
                    authors[post.author_id] = item.get("author") or {}
            run.add(save_posts(conn, posts, index))
            set_state(conn, key, newest.isoformat())
            conn.commit()

        if authors:
            for prof in client.profiles(list(authors)):
                upsert_author(conn, "bluesky", prof["did"], prof.get("handle"),
                              prof.get("displayName"), prof.get("followersCount"))
    return run.items
