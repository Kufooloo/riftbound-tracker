"""LLM tagging: confirm which cards, legends or decks a post is about and score sentiment.

Posts are sent in batches with the candidate entities the alias matcher found, plus the
full legend list (stable, so it is prompt-cached). The model returns strict JSON through
structured outputs. Results go to `mention` with method='llm'.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from typing import Any, Protocol

import psycopg

from .db import tracked_run

log = logging.getLogger(__name__)

PROMPT_VERSION = "v2"
REASONS = ["meta_strength", "price_talk", "new_tech", "ban_or_errata", "supply_or_pull_rate",
           "art_or_collectibility", "other"]
STANCES = ["bullish", "bearish", "neutral"]
MAX_TEXT_CHARS = 1500

SYSTEM_PROMPT = """You tag social media posts about Riftbound, the League of Legends trading card game.

For each post, decide whether it is about Riftbound at all. Posts about the League of Legends
video game, its skins or esports are not relevant, even when they name the same champions.

For a relevant post, list every Riftbound card, legend or deck archetype the post expresses a
view about. Use only entity ids from that post's candidate list or from the legend list below.
If a post discusses a deck by its legend ("Jinx aggro"), tag the legend. Skip entities that are
only named in passing with no view expressed.

For each tagged entity give:
- stance: "bullish" if the post suggests the card is strong, rising in play, in demand or
  undervalued; "bearish" if weak, falling out of the meta, oversupplied, overpriced or at risk
  of a ban; "neutral" otherwise.
- score: from -1.0 (very bearish) to 1.0 (very bullish).
- reason: the main reason for the view, one of: meta_strength, price_talk, new_tech,
  ban_or_errata, supply_or_pull_rate, art_or_collectibility, other.

Also give each post's language as an ISO 639-1 code ("en", "fr", "ja", ...). If the post is not
in English, put a faithful English translation of the whole post in "english_text", keeping card
names as written; for English posts leave "english_text" empty.

Return one entry per post id you were given, in any order."""

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "posts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "post_id": {"type": "integer"},
                    "relevant": {"type": "boolean"},
                    "language": {"type": "string"},
                    "english_text": {"type": "string"},
                    "mentions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "entity_id": {"type": "integer"},
                                "stance": {"type": "string", "enum": STANCES},
                                "score": {"type": "number"},
                                "reason": {"type": "string", "enum": REASONS},
                            },
                            "required": ["entity_id", "stance", "score", "reason"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["post_id", "relevant", "language", "english_text", "mentions"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["posts"],
    "additionalProperties": False,
}


class MessagesClient(Protocol):
    def create(self, **kwargs: Any) -> Any: ...


@dataclass
class PostForTagging:
    id: int
    source: str
    text: str
    candidates: dict[int, str]          # entity_id -> name
    likes: int = 0
    reposts: int = 0
    replies: int = 0
    views: int = 0
    followers: int = 0
    boost: float = 1.0


def reach_weight(p: PostForTagging) -> float:
    """Engagement- and audience-based weight, capped so one big creator can't dominate."""
    engagement = math.log1p((p.likes or 0) + 2 * (p.reposts or 0) + (p.replies or 0))
    audience = 0.5 * math.log10(1 + (p.followers or 0))
    views = 0.5 * math.log10(1 + (p.views or 0))
    return round(min(1.0 + engagement + audience + views, 10.0) * (p.boost or 1.0), 3)


def legend_block(conn: psycopg.Connection) -> str:
    rows = conn.execute(
        "SELECT DISTINCT ON (name) id, name FROM entity WHERE type = 'legend' ORDER BY name, alternate_art, id"
    ).fetchall()
    lines = "\n".join(f"{eid}: {name}" for eid, name in rows)
    return f"Legend list (entity id: name):\n{lines}" if lines else "Legend list: (none loaded yet)"


def legend_ids(conn: psycopg.Connection) -> set[int]:
    return {r[0] for r in conn.execute("SELECT id FROM entity WHERE type = 'legend'")}


def load_untagged(conn: psycopg.Connection, limit: int) -> list[PostForTagging]:
    rows = conn.execute(
        """
        SELECT p.id, p.source, coalesce(p.title || E'\n', '') || p.text,
               coalesce(p.likes, 0), coalesce(p.reposts, 0), coalesce(p.replies, 0), coalesce(p.views, 0),
               coalesce(a.followers, 0), coalesce(a.boost, 1.0)
        FROM post p
        LEFT JOIN author a ON a.author_id = p.author_id
             AND a.source = CASE WHEN p.source LIKE 'youtube%%' THEN 'youtube' ELSE p.source END
        WHERE p.tagged_at IS NULL
        ORDER BY p.created_at DESC
        LIMIT %s
        """,
        (limit,),
    ).fetchall()
    posts = [PostForTagging(id=r[0], source=r[1], text=r[2][:MAX_TEXT_CHARS], candidates={},
                            likes=r[3], reposts=r[4], replies=r[5], views=r[6], followers=r[7],
                            boost=r[8]) for r in rows]
    if posts:
        by_id = {p.id: p for p in posts}
        for post_id, eid, name in conn.execute(
            """
            SELECT m.post_id, e.id, e.name FROM mention m JOIN entity e ON e.id = m.entity_id
            WHERE m.method = 'alias' AND m.post_id = ANY(%s)
            """,
            (list(by_id),),
        ):
            by_id[post_id].candidates[eid] = name
    return posts


def batch_prompt(posts: list[PostForTagging]) -> str:
    items = []
    for p in posts:
        items.append({
            "post_id": p.id,
            "source": p.source,
            "text": p.text,
            "candidates": [{"entity_id": eid, "name": name} for eid, name in sorted(p.candidates.items())][:40],
        })
    return "Tag these posts:\n" + json.dumps(items, ensure_ascii=False)


def parse_result(text: str, posts: list[PostForTagging], legends: set[int]) -> dict[int, dict]:
    """Validate the model's JSON against what we sent. Unknown posts or entity ids are dropped."""
    data = json.loads(text)
    by_id = {p.id: p for p in posts}
    out: dict[int, dict] = {}
    for item in data.get("posts", []):
        post = by_id.get(item.get("post_id"))
        if post is None:
            continue
        allowed = set(post.candidates) | legends
        mentions = []
        seen = set()
        for m in item.get("mentions", []) if item.get("relevant") else []:
            eid = m.get("entity_id")
            if eid not in allowed or eid in seen or m.get("stance") not in STANCES:
                continue
            seen.add(eid)
            score = max(-1.0, min(1.0, float(m.get("score", 0))))
            reason = m.get("reason") if m.get("reason") in REASONS else "other"
            mentions.append({"entity_id": eid, "stance": m["stance"], "score": score, "reason": reason})
        lang = (item.get("language") or "").strip().lower()[:8] or None
        english = (item.get("english_text") or "").strip()
        out[post.id] = {"relevant": bool(item.get("relevant")), "mentions": mentions, "language": lang,
                        "english_text": english if english and lang != "en" else None}
    return out


def tag_batch(client: MessagesClient, model: str, legends_text: str, posts: list[PostForTagging],
              legends: set[int]) -> tuple[dict[int, dict], Any]:
    response = client.create(
        model=model,
        max_tokens=8000,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
        system=[
            {"type": "text", "text": SYSTEM_PROMPT},
            {"type": "text", "text": legends_text, "cache_control": {"type": "ephemeral"}},
        ],
        messages=[{"role": "user", "content": batch_prompt(posts)}],
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("model declined this batch")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("model output was cut off; lower LLM_BATCH_SIZE")
    text = next(b.text for b in response.content if b.type == "text")
    return parse_result(text, posts, legends), response.usage


def record_usage(conn: psycopg.Connection, purpose: str, model: str, posts: int, usage: Any) -> None:
    conn.execute(
        "INSERT INTO llm_usage (purpose, model, posts, input_tokens, output_tokens, cache_read_tokens) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (purpose, model, posts, getattr(usage, "input_tokens", 0) or 0,
         getattr(usage, "output_tokens", 0) or 0, getattr(usage, "cache_read_input_tokens", 0) or 0),
    )


def posts_tagged_today(conn: psycopg.Connection) -> int:
    return conn.execute(
        "SELECT coalesce(sum(posts), 0) FROM llm_usage WHERE purpose = 'tagging' AND at > now() - interval '1 day'"
    ).fetchone()[0]


def run(conn: psycopg.Connection, client: MessagesClient, model: str, batch_size: int = 25,
        max_posts: int = 300, daily_limit: int = 3000) -> int:
    """Tag up to max_posts untagged posts, newest first, within the daily post limit."""
    with tracked_run(conn, "tagger") as counter:
        budget = min(max_posts, max(daily_limit - posts_tagged_today(conn), 0))
        if budget == 0:
            log.info("daily tagging limit reached (%d posts)", daily_limit)
            return 0
        posts = load_untagged(conn, budget)
        legends_text, legends = legend_block(conn), legend_ids(conn)
        version = f"{model}:{PROMPT_VERSION}"
        for i in range(0, len(posts), batch_size):
            batch = posts[i:i + batch_size]
            results, usage = tag_batch(client, model, legends_text, batch, legends)
            record_usage(conn, "tagging", model, len(batch), usage)
            for p in batch:
                res = results.get(p.id)
                if res is None:
                    continue  # model skipped it; it stays untagged and is retried next run
                weight = reach_weight(p)
                for m in res["mentions"]:
                    conn.execute(
                        """
                        INSERT INTO mention (post_id, entity_id, method, model_version, stance, score, reason, weight)
                        VALUES (%s, %s, 'llm', %s, %s, %s, %s, %s)
                        ON CONFLICT (post_id, entity_id, method, model_version) DO UPDATE SET
                            stance = EXCLUDED.stance, score = EXCLUDED.score,
                            reason = EXCLUDED.reason, weight = EXCLUDED.weight
                        """,
                        (p.id, m["entity_id"], version, m["stance"], m["score"], m["reason"], weight),
                    )
                conn.execute("UPDATE post SET tagged_at = now(), lang_detected = %s, text_en = %s WHERE id = %s",
                             (res.get("language"), res.get("english_text"), p.id))
                counter.add()
            conn.commit()
    return counter.items


TRANSLATE_SCHEMA = {
    "type": "object",
    "properties": {"posts": {"type": "array", "items": {
        "type": "object",
        "properties": {"post_id": {"type": "integer"}, "language": {"type": "string"},
                       "english_text": {"type": "string"}},
        "required": ["post_id", "language", "english_text"], "additionalProperties": False}}},
    "required": ["posts"], "additionalProperties": False,
}


def translate_backlog(conn: psycopg.Connection, client: MessagesClient, model: str, days: int = 30,
                      batch_size: int = 25, limit: int = 2000) -> int:
    """Detect language and translate tagged posts from before translation existed."""
    rows = conn.execute(
        """
        SELECT p.id, coalesce(p.title || E'\n', '') || p.text FROM post p
        WHERE p.tagged_at IS NOT NULL AND p.lang_detected IS NULL AND p.created_at > now() - %s * interval '1 day'
          AND EXISTS (SELECT 1 FROM mention m WHERE m.post_id = p.id AND m.method = 'llm')
        ORDER BY p.created_at DESC LIMIT %s
        """, (days, limit)).fetchall()
    done = 0
    for i in range(0, len(rows), batch_size):
        batch = rows[i:i + batch_size]
        response = client.create(
            model=model, max_tokens=8000,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": TRANSLATE_SCHEMA}},
            system="For each post give its language as an ISO 639-1 code. If it is not English, give a faithful "
                   "English translation of the whole post, keeping card names as written; otherwise leave "
                   "english_text empty.",
            messages=[{"role": "user", "content": json.dumps(
                [{"post_id": pid, "text": text[:MAX_TEXT_CHARS]} for pid, text in batch], ensure_ascii=False)}],
        )
        record_usage(conn, "translate", model, len(batch), response.usage)
        if response.stop_reason != "end_turn":
            raise RuntimeError(f"translation stopped early ({response.stop_reason}); lower the batch size")
        text = next(b.text for b in response.content if b.type == "text")
        ids = {pid for pid, _ in batch}
        for item in json.loads(text).get("posts", []):
            if item.get("post_id") not in ids:
                continue
            lang = (item.get("language") or "").strip().lower()[:8] or None
            english = (item.get("english_text") or "").strip() or None
            conn.execute("UPDATE post SET lang_detected = %s, text_en = %s WHERE id = %s",
                         (lang, english if lang != "en" else None, item["post_id"]))
            done += 1
        conn.commit()
    return done


def anthropic_messages(api_key: str | None) -> MessagesClient:
    import anthropic

    client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
    return client.messages
