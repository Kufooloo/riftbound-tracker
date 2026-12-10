"""Alert rules over signal_daily, with optional LLM notes, sent to a Discord webhook.

Rules (thresholds are settings, see .env.example):
- buzz_spike:  buzz z-score >= ALERT_BUZZ_Z and price up less than 5% over 3 days
- new_tech:    in >= ALERT_NEW_TECH_DECKS top decks this week after fewer than 1 last week
- dip_watch:   price within 5% of its 30-day low while 7-day sentiment stays >= 0.3 (>= 3 mentions)
- sell_watch:  price up >= ALERT_SELL_PCT over 7 days while buzz is below its baseline
- collector_down: a collector has had no successful run for 24 hours
The same rule for the same card is not repeated within ALERT_COOLDOWN_DAYS.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from dataclasses import dataclass
from typing import Any

import psycopg

from .http import Http
from .tagger import MessagesClient, record_usage

log = logging.getLogger(__name__)

COLLECTORS = ("catalog", "prices_tcgplayer", "bluesky", "youtube", "topdeck", "tagger", "signals")


@dataclass
class Thresholds:
    buzz_z: float = 2.5
    new_tech_decks: int = 3
    sell_pct: float = 0.30
    cooldown_days: int = 3
    min_price: float = 1.0      # ignore bulk cards under this market price


@dataclass
class Alert:
    rule: str
    entity_id: int | None
    name: str
    message: str
    note: str | None = None


RULE_SQL = """
SELECT s.entity_id, e.name, s.market_price, s.price_change_3d, s.price_change_7d, s.buzz_zscore,
       s.mentions_7d, s.sentiment_7d, s.deck_count_7d, s.deck_count_prev_7d, s.price_low_30d,
       s.weighted_mentions
FROM signal_daily s JOIN entity e ON e.id = s.entity_id
WHERE s.date = %s
"""


def evaluate(rows: list[tuple], t: Thresholds) -> list[Alert]:
    alerts: list[Alert] = []
    for (eid, name, price, ch3, ch7, z, m7, sent7, d7, dprev, low30, wm) in rows:
        price = float(price) if price is not None else None
        priced = price is not None and price >= t.min_price
        p = f"${price:,.2f}" if price is not None else "no price"
        if z is not None and z >= t.buzz_z and (ch3 is None or ch3 < 0.05) and (wm or 0) >= 3:
            alerts.append(Alert("buzz_spike", eid, name,
                                f"Buzz spike: {name}. Chatter is {z:.1f} standard deviations above normal "
                                f"while the price ({p}) is flat."))
        if (d7 or 0) >= t.new_tech_decks and (dprev or 0) < 1:
            alerts.append(Alert("new_tech", eid, name,
                                f"New tech: {name} appeared in {int(d7)} top decks this week, none last week. Price {p}."))
        if priced and low30 is not None and price <= float(low30) * 1.05 and (sent7 or 0) >= 0.3 and (m7 or 0) >= 3:
            alerts.append(Alert("dip_watch", eid, name,
                                f"Dip watch: {name} is near its 30-day low ({p}) while sentiment stays positive "
                                f"({sent7:+.2f} over {int(m7)} mentions)."))
        if priced and ch7 is not None and ch7 >= t.sell_pct and (z is None or z < 0):
            alerts.append(Alert("sell_watch", eid, name,
                                f"Sell watch: {name} is up {ch7:.0%} in 7 days ({p}) and chatter is cooling."))
    return alerts


def collector_alerts(conn: psycopg.Connection) -> list[Alert]:
    out = []
    for collector in COLLECTORS:
        row = conn.execute(
            """
            SELECT max(started_at) FILTER (WHERE status = 'ok'), max(started_at)
            FROM collector_run WHERE collector = %s
            """,
            (collector,),
        ).fetchone()
        last_ok, last_any = row
        if last_any is None:
            continue   # never configured (e.g. no API key), not an outage
        if last_ok is None or last_ok < dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24):
            err = conn.execute(
                "SELECT error FROM collector_run WHERE collector = %s AND status = 'error' "
                "ORDER BY started_at DESC LIMIT 1", (collector,)).fetchone()
            reason = f" Last error: {err[0][:200]}" if err and err[0] else ""
            out.append(Alert("collector_down", None, collector,
                             f"Collector down: {collector} has had no successful run for 24 hours.{reason}"))
    return out


def not_recent(conn: psycopg.Connection, alert: Alert, today: dt.date, cooldown: int) -> bool:
    if alert.rule == "collector_down":   # one reminder per collector per day
        row = conn.execute(
            "SELECT 1 FROM alert_log WHERE rule = 'collector_down' AND message LIKE %s AND date >= %s LIMIT 1",
            (f"Collector down: {alert.name} %", today),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT 1 FROM alert_log WHERE rule = %s AND entity_id = %s AND date > %s LIMIT 1",
            (alert.rule, alert.entity_id, today - dt.timedelta(days=cooldown)),
        ).fetchone()
    return row is None


NOTE_SCHEMA = {
    "type": "object",
    "properties": {"notes": {"type": "array", "items": {
        "type": "object",
        "properties": {"index": {"type": "integer"}, "note": {"type": "string"}},
        "required": ["index", "note"], "additionalProperties": False}}},
    "required": ["notes"], "additionalProperties": False,
}


def add_notes(conn: psycopg.Connection, client: MessagesClient, model: str, alerts: list[Alert]) -> None:
    """One call for all card alerts: a two-sentence 'why' note from the top recent posts."""
    card_alerts = [a for a in alerts if a.entity_id is not None]
    if not card_alerts:
        return
    items = []
    for i, a in enumerate(card_alerts):
        posts = [r[0][:400] for r in conn.execute(
            """
            SELECT coalesce(p.title || ': ', '') || p.text FROM mention m JOIN post p ON p.id = m.post_id
            WHERE m.entity_id = %s AND m.method = 'llm' AND p.created_at > now() - interval '7 days'
            ORDER BY m.weight DESC NULLS LAST LIMIT 5
            """, (a.entity_id,))]
        items.append({"index": i, "alert": a.message, "recent_posts": posts})
    response = client.create(
        model=model, max_tokens=4000,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": NOTE_SCHEMA}},
        system="You write short notes for a Riftbound card price tracker. For each alert, explain in at most two "
               "plain sentences why the card is moving, based only on the posts given. If the posts don't explain "
               "it or look like hype or noise, say so.",
        messages=[{"role": "user", "content": json.dumps(items, ensure_ascii=False)}],
    )
    record_usage(conn, "alert_note", model, len(card_alerts), response.usage)
    if response.stop_reason != "end_turn":
        return
    text = next((b.text for b in response.content if b.type == "text"), "{}")
    for n in json.loads(text).get("notes", []):
        if 0 <= n.get("index", -1) < len(card_alerts):
            card_alerts[n["index"]].note = n["note"]


def send_discord(http: Http, webhook: str, alert: Alert, dashboard_url: str | None) -> None:
    text = alert.message
    if alert.note:
        text += f"\n> {alert.note}"
    if dashboard_url and alert.entity_id is not None:
        text += f"\n{dashboard_url.rstrip('/')}/?entity={alert.entity_id}"
    resp = http.request("POST", webhook, json={"content": text[:1900]})
    resp.raise_for_status()


def run(conn: psycopg.Connection, http: Http, webhook: str | None, thresholds: Thresholds,
        client: MessagesClient | None = None, model: str | None = None,
        dashboard_url: str | None = None, today: dt.date | None = None) -> int:
    from .db import tracked_run

    with tracked_run(conn, "alerts") as counter:
        latest = conn.execute("SELECT max(date) FROM signal_daily").fetchone()[0]
        today = today or dt.datetime.now(dt.timezone.utc).date()
        alerts = evaluate(conn.execute(RULE_SQL, (latest,)).fetchall(), thresholds) if latest else []
        alerts += collector_alerts(conn)
        alerts = [a for a in alerts if not_recent(conn, a, today, thresholds.cooldown_days)]
        if not alerts:
            return 0
        if client and model:
            try:
                add_notes(conn, client, model, alerts)
            except Exception:
                log.exception("alert notes failed; sending alerts without them")
        for a in alerts:
            sent = False
            if webhook:
                send_discord(http, webhook, a, dashboard_url)
                sent = True
            conn.execute(
                "INSERT INTO alert_log (rule, entity_id, date, message, note, sent) VALUES (%s, %s, %s, %s, %s, %s)",
                (a.rule, a.entity_id, today, a.message, a.note, sent),
            )
            counter.add()
            conn.commit()
    return counter.items
