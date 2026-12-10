"""Nightly features per entity per day, written to signal_daily.

alert_score = buzz z-score
            + 10 x (deck share this week - deck share last week)
            - 10 x price change over 7 days (as a fraction)
so it rises when chatter and tournament play jump before the price has moved.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections import defaultdict

import pandas as pd
import psycopg

from .db import tracked_run
from .text import normalize

log = logging.getLogger(__name__)

WINDOW_DAYS = 60          # rows rebuilt each run
BASELINE_DAYS = 14        # buzz baseline
MIN_STD = 1.0             # floor so a quiet card's first mention isn't a z-score of 50


def _frame(conn: psycopg.Connection, sql: str, params: tuple, columns: list[str]) -> pd.DataFrame:
    return pd.DataFrame(conn.execute(sql, params).fetchall(), columns=columns)


def mention_daily(conn: psycopg.Connection, start: dt.date) -> pd.DataFrame:
    return _frame(conn, """
        SELECT m.entity_id, (p.created_at AT TIME ZONE 'UTC')::date AS date,
               count(*) AS mention_count, sum(coalesce(m.weight, 1)) AS weighted_mentions,
               sum(m.score * coalesce(m.weight, 1)) AS score_x_weight
        FROM mention m JOIN post p ON p.id = m.post_id
        WHERE m.method = 'llm' AND p.created_at >= %s
        GROUP BY 1, 2
    """, (start,), ["entity_id", "date", "mention_count", "weighted_mentions", "score_x_weight"])


def price_daily(conn: psycopg.Connection, start: dt.date) -> pd.DataFrame:
    """Market price per entity per day, using its non-foil printing when there is one."""
    return _frame(conn, """
        SELECT DISTINCT ON (t.entity_id, s.ts) t.entity_id, s.ts AS date, s.market
        FROM price_snapshot s JOIN tcg_product t ON t.product_id = s.product_id
        WHERE t.entity_id IS NOT NULL AND s.source = 'tcgplayer' AND s.market IS NOT NULL AND s.ts >= %s
        ORDER BY t.entity_id, s.ts, (s.sub_type = 'Normal') DESC, s.market
    """, (start,), ["entity_id", "date", "market"])


def deck_daily(conn: psycopg.Connection, start: dt.date) -> tuple[pd.DataFrame, pd.Series]:
    """(entity_id, date, decks containing it) and total decks per date."""
    names: dict[str, set[int]] = defaultdict(set)
    for eid, name in conn.execute("SELECT id, name FROM entity"):
        names[normalize(name)].add(eid)
    for alias, eid in conn.execute("SELECT alias, entity_id FROM entity_alias e JOIN entity n ON n.id = e.entity_id WHERE n.type = 'legend'"):
        names[normalize(alias)].add(eid)

    counts: dict[tuple[int, dt.date], int] = defaultdict(int)
    totals: dict[dt.date, int] = defaultdict(int)
    for event_date, legend, cards in conn.execute(
        "SELECT event_date, legend, cards FROM deck_result WHERE event_date >= %s", (start,)
    ):
        totals[event_date] += 1
        found: set[int] = set()
        for card in cards or []:
            found |= names.get(normalize(card.get("name", "")), set())
        if legend:
            found |= names.get(normalize(legend), set())
        for eid in found:
            counts[(eid, event_date)] += 1
    df = pd.DataFrame([(e, d, n) for (e, d), n in counts.items()], columns=["entity_id", "date", "decks"])
    return df, pd.Series(totals, dtype="float64")


def compute(mentions: pd.DataFrame, prices: pd.DataFrame, decks: pd.DataFrame, deck_totals: pd.Series,
            start: dt.date, end: dt.date) -> pd.DataFrame:
    """Pure function: build one row per (entity, date) between start and end inclusive."""
    days = pd.date_range(start, end, freq="D").date
    entities = set(mentions.entity_id) | set(prices.entity_id) | set(decks.entity_id)
    if not entities:
        return pd.DataFrame()
    idx = pd.MultiIndex.from_product([sorted(entities), days], names=["entity_id", "date"])
    df = pd.DataFrame(index=idx).reset_index()

    df = df.merge(mentions, how="left", on=["entity_id", "date"])
    df = df.merge(prices, how="left", on=["entity_id", "date"])
    df = df.merge(decks, how="left", on=["entity_id", "date"])
    for col in ("mention_count", "weighted_mentions", "score_x_weight", "decks"):
        df[col] = df[col].fillna(0.0).astype(float)
    df["market"] = df["market"].astype(float)
    df = df.sort_values(["entity_id", "date"]).reset_index(drop=True)

    g = df.groupby("entity_id", group_keys=False)
    df["market"] = g["market"].ffill()   # carry the last known price over gaps

    def per_entity(x: pd.DataFrame) -> pd.DataFrame:
        x = x.copy()
        base = x["weighted_mentions"].shift(1).rolling(BASELINE_DAYS, min_periods=1)
        mean, std = base.mean().fillna(0.0), base.std().fillna(0.0).clip(lower=MIN_STD)
        x["buzz_zscore"] = (x["weighted_mentions"] - mean) / std
        w7 = x["weighted_mentions"].rolling(7, min_periods=1).sum()
        sw7 = x["score_x_weight"].rolling(7, min_periods=1).sum()
        x["sentiment_7d"] = (sw7 / w7).where(w7 > 0)
        x["weighted_sentiment"] = (x["score_x_weight"] / x["weighted_mentions"]).where(x["weighted_mentions"] > 0)
        x["mentions_7d"] = x["mention_count"].rolling(7, min_periods=1).sum()
        x["deck_count_7d"] = x["decks"].rolling(7, min_periods=1).sum()
        x["deck_count_prev_7d"] = x["deck_count_7d"].shift(7).fillna(0.0)
        m = x["market"]
        x["price_change_1d"] = m / m.shift(1) - 1
        x["price_change_3d"] = m / m.shift(3) - 1
        x["price_change_7d"] = m / m.shift(7) - 1
        x["price_low_30d"] = m.rolling(30, min_periods=1).min()
        x["price_high_30d"] = m.rolling(30, min_periods=1).max()
        return x

    df = pd.concat([per_entity(x) for _, x in g], ignore_index=True)

    total = pd.Series(deck_totals, dtype="float64")
    total.index = pd.Index(total.index)
    daily_total = pd.Series(0.0, index=pd.Index(days)).add(total, fill_value=0.0).reindex(days, fill_value=0.0)
    total_7d = daily_total.rolling(7, min_periods=1).sum()
    total_prev_7d = total_7d.shift(7).fillna(0.0)
    df["deck_total_7d"] = df["date"].map(total_7d)
    df["deck_total_prev_7d"] = df["date"].map(total_prev_7d)
    df["deck_share"] = (df["deck_count_7d"] / df["deck_total_7d"]).where(df["deck_total_7d"] > 0, 0.0)
    prev_share = (df["deck_count_prev_7d"] / df["deck_total_prev_7d"]).where(df["deck_total_prev_7d"] > 0, 0.0)

    price_move = df["price_change_7d"].fillna(0.0)
    df["alert_score"] = df["buzz_zscore"] + 10 * (df["deck_share"] - prev_share) - 10 * price_move
    return df


COLUMNS = ["date", "entity_id", "mention_count", "weighted_mentions", "weighted_sentiment", "buzz_zscore",
           "deck_share", "deck_count_7d", "deck_count_prev_7d", "market_price", "price_change_1d",
           "price_change_3d", "price_change_7d", "price_low_30d", "price_high_30d", "sentiment_7d",
           "mentions_7d", "alert_score"]


def _clean(v):
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    return v.item() if hasattr(v, "item") else v


def run(conn: psycopg.Connection, today: dt.date | None = None) -> int:
    today = today or dt.datetime.now(dt.timezone.utc).date()
    start = today - dt.timedelta(days=WINDOW_DAYS)
    lookback = start - dt.timedelta(days=30)   # extra history for rolling windows
    with tracked_run(conn, "signals") as counter:
        decks, totals = deck_daily(conn, lookback)
        df = compute(mention_daily(conn, lookback), price_daily(conn, lookback), decks, totals, lookback, today)
        if df.empty:
            return 0
        df = df[df["date"] >= start].rename(columns={"market": "market_price"})
        df = df[df["market_price"].notna() | (df["mentions_7d"] > 0) | (df["deck_count_7d"] > 0)]
        rows = [tuple(_clean(r[c]) for c in COLUMNS) for _, r in df.iterrows()]
        conn.execute("DELETE FROM signal_daily WHERE date >= %s", (start,))
        with conn.cursor() as cur:
            cur.executemany(
                f"INSERT INTO signal_daily ({', '.join(COLUMNS)}) VALUES ({', '.join(['%s'] * len(COLUMNS))})",
                rows,
            )
        counter.add(len(rows))
    return counter.items
