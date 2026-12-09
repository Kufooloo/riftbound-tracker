"""YouTube collector using the YouTube Data API v3 (free key, 10,000 units/day).

Quota per run, roughly: search.list 1 call per query page (search has its own 100 calls/day
bucket), videos.list and channels.list 1 unit per 50 ids, commentThreads.list 1 unit per
video. With the default 3-hour schedule this stays well under the free limits.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Iterable

import psycopg

from ..db import get_state, set_state, tracked_run
from ..http import Http
from .common import Post, load_alias_index, parse_time, save_posts, upsert_author

log = logging.getLogger(__name__)

API = "https://www.googleapis.com/youtube/v3"
MAX_SEARCH_PAGES = 2
FIRST_RUN_LOOKBACK = dt.timedelta(days=14)


def _int(value) -> int | None:
    return int(value) if value not in (None, "") else None


def _chunks(items: list[str], n: int = 50) -> Iterable[list[str]]:
    for i in range(0, len(items), n):
        yield items[i:i + n]


class YouTube:
    def __init__(self, http: Http, api_key: str) -> None:
        self.http = http
        self.key = api_key

    def get(self, path: str, **params) -> dict:
        return self.http.get_json(f"{API}/{path}", params={**params, "key": self.key})

    def search_video_ids(self, query: str, since: dt.datetime) -> list[str]:
        ids: list[str] = []
        token = None
        for _ in range(MAX_SEARCH_PAGES):
            params = dict(part="id", q=query, type="video", order="date", maxResults=50,
                          publishedAfter=since.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
            if token:
                params["pageToken"] = token
            data = self.get("search", **params)
            ids += [it["id"]["videoId"] for it in data.get("items", []) if it.get("id", {}).get("videoId")]
            token = data.get("nextPageToken")
            if not token:
                break
        return ids

    def videos(self, ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for chunk in _chunks(ids):
            out += self.get("videos", part="snippet,statistics", id=",".join(chunk)).get("items", [])
        return out

    def channels(self, ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for chunk in _chunks(ids):
            out += self.get("channels", part="snippet,statistics", id=",".join(chunk)).get("items", [])
        return out

    def comments(self, video_id: str) -> list[dict]:
        resp = self.http.request("GET", f"{API}/commentThreads", params=dict(
            part="snippet", videoId=video_id, maxResults=100, order="relevance",
            textFormat="plainText", key=self.key))
        if resp.status_code == 403:  # comments disabled on this video
            return []
        resp.raise_for_status()
        return resp.json().get("items", [])


def video_post(v: dict, query: str | None) -> Post:
    sn, st = v.get("snippet", {}), v.get("statistics", {})
    return Post(
        source="youtube_video", external_id=v["id"], title=sn.get("title"),
        text=sn.get("description") or "", created_at=parse_time(sn["publishedAt"]),
        url=f"https://www.youtube.com/watch?v={v['id']}", author_id=sn.get("channelId"),
        lang=sn.get("defaultAudioLanguage") or sn.get("defaultLanguage"),
        likes=_int(st.get("likeCount")), replies=_int(st.get("commentCount")),
        views=_int(st.get("viewCount")), matched_query=query, raw=v,
    )


def comment_post(thread: dict) -> Post:
    top = thread["snippet"]["topLevelComment"]
    sn = top["snippet"]
    return Post(
        source="youtube_comment", external_id=top["id"], parent_id=sn.get("videoId"),
        text=sn.get("textOriginal") or sn.get("textDisplay") or "",
        created_at=parse_time(sn["publishedAt"]),
        url=f"https://www.youtube.com/watch?v={sn.get('videoId')}&lc={top['id']}",
        author_id=(sn.get("authorChannelId") or {}).get("value"),
        likes=_int(sn.get("likeCount")), replies=_int(thread["snippet"].get("totalReplyCount")),
        raw=thread,
    )


def collect(conn: psycopg.Connection, http: Http, api_key: str | None, queries: list[str],
            comment_days: int = 3) -> int:
    if not api_key:
        log.info("YOUTUBE_API_KEY not set, skipping YouTube")
        return 0
    with tracked_run(conn, "youtube") as run:
        yt = YouTube(http, api_key)
        index = load_alias_index(conn)
        now = dt.datetime.now(dt.timezone.utc)

        found: dict[str, str] = {}
        for query in queries:
            key = f"youtube.since.{query}"
            since_raw = get_state(conn, key)
            since = parse_time(since_raw) if since_raw else now - FIRST_RUN_LOOKBACK
            for vid in yt.search_video_ids(query, since):
                found.setdefault(vid, query)
            set_state(conn, key, now.isoformat())

        # Refresh stats for new videos plus anything from the last few days.
        recent = [r[0] for r in conn.execute(
            "SELECT external_id FROM post WHERE source = 'youtube_video' AND created_at > %s",
            (now - dt.timedelta(days=comment_days),))]
        ids = list(dict.fromkeys([*found, *recent]))
        videos = yt.videos(ids)
        run.add(save_posts(conn, [video_post(v, found.get(v["id"])) for v in videos], index))

        channel_ids = sorted({v["snippet"]["channelId"] for v in videos if v.get("snippet")})
        for ch in yt.channels(channel_ids):
            upsert_author(conn, "youtube", ch["id"], ch["snippet"].get("customUrl"),
                          ch["snippet"].get("title"), _int(ch.get("statistics", {}).get("subscriberCount")))
        conn.commit()

        for v in videos:
            if parse_time(v["snippet"]["publishedAt"]) < now - dt.timedelta(days=comment_days):
                continue
            run.add(save_posts(conn, [comment_post(t) for t in yt.comments(v["id"])], index))
            conn.commit()
    return run.items
