"""Tagging, signals and alerts. The Claude client is a fake; Discord is mocked with respx."""

import datetime as dt
import json
from types import SimpleNamespace

import httpx
import pandas as pd
import respx

from rbt import alerts, signals, tagger
from rbt.collectors.common import Post, load_alias_index, save_posts
from tests.test_integration import _seed_catalog


class FakeMessages:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        payload = self.reply(kwargs) if callable(self.reply) else self.reply
        return SimpleNamespace(
            stop_reason="end_turn",
            content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=json.dumps(payload))],
            usage=SimpleNamespace(input_tokens=1000, output_tokens=200, cache_read_input_tokens=0),
        )


def _entity(conn, name):
    return conn.execute("SELECT id FROM entity WHERE name = %s", (name,)).fetchone()[0]


def _add_post(conn, ext, text, when=None, likes=0):
    when = when or dt.datetime.now(dt.timezone.utc)
    save_posts(conn, [Post("bluesky", ext, text, when, likes=likes)], load_alias_index(conn))
    conn.commit()
    return conn.execute("SELECT id FROM post WHERE external_id = %s", (ext,)).fetchone()[0]


def test_reach_weight_is_capped():
    small = tagger.PostForTagging(1, "bluesky", "", {})
    huge = tagger.PostForTagging(2, "bluesky", "", {}, likes=10**6, reposts=10**6, views=10**9, followers=10**8)
    assert tagger.reach_weight(small) == 1.0
    assert tagger.reach_weight(huge) == 10.0


def test_parse_result_drops_unknown_ids_and_clamps():
    p = tagger.PostForTagging(7, "bluesky", "x", {11: "Jinx"})
    text = json.dumps({"posts": [
        {"post_id": 7, "relevant": True, "language": "en", "english_text": "", "mentions": [
            {"entity_id": 11, "stance": "bullish", "score": 3.0, "reason": "meta_strength"},
            {"entity_id": 999, "stance": "bearish", "score": -0.5, "reason": "other"},   # not a candidate
            {"entity_id": 50, "stance": "neutral", "score": 0, "reason": "new_tech"}]},  # a legend: allowed
        {"post_id": 8, "relevant": True, "mentions": []}]})                             # not sent: ignored
    out = tagger.parse_result(text, [p], legends={50})
    assert out == {7: {"relevant": True, "mentions": [
        {"entity_id": 11, "stance": "bullish", "score": 1.0, "reason": "meta_strength"},
        {"entity_id": 50, "stance": "neutral", "score": 0.0, "reason": "new_tech"}],
        "language": "en", "english_text": None}}


def test_tagger_run_writes_llm_mentions_and_usage(conn, http):
    _seed_catalog(conn, http)
    jinx = _entity(conn, "Jinx, Loose Cannon")
    pid = _add_post(conn, "p1", "Riftbound: Jinx is busted, buying now", likes=10)
    other = _add_post(conn, "p2", "Riftbound release party tonight")

    def reply(kwargs):
        sent = json.loads(kwargs["messages"][0]["content"].split("\n", 1)[1])
        assert {s["post_id"] for s in sent} == {pid, other}
        assert any(c["entity_id"] == jinx for s in sent for c in s["candidates"])
        return {"posts": [
            {"post_id": pid, "relevant": True, "language": "en", "english_text": "", "mentions": [
                {"entity_id": jinx, "stance": "bullish", "score": 0.8, "reason": "price_talk"}]},
            {"post_id": other, "relevant": True, "language": "fr", "english_text": "Riftbound party tonight",
             "mentions": []}]}

    fake = FakeMessages(reply)
    assert tagger.run(conn, fake, "claude-haiku-5-5") == 2
    call = fake.calls[0]
    assert call["model"] == "claude-haiku-5-5"
    assert call["output_config"]["format"]["type"] == "json_schema"
    assert "Jinx, Loose Cannon" in call["system"][1]["text"]        # legend list, cached block
    row = conn.execute("SELECT stance, score, weight, model_version FROM mention WHERE method = 'llm'").fetchone()
    assert row[0] == "bullish" and abs(row[1] - 0.8) < 1e-6 and row[2] > 1 and row[3] == "claude-haiku-5-5:v2"
    assert conn.execute("SELECT count(*) FROM post WHERE tagged_at IS NULL").fetchone()[0] == 0
    assert conn.execute("SELECT posts, input_tokens FROM llm_usage").fetchone() == (2, 1000)
    langs = dict(conn.execute("SELECT external_id, lang_detected || ':' || coalesce(text_en, '') FROM post"))
    assert langs == {"p1": "en:", "p2": "fr:Riftbound party tonight"}
    assert tagger.run(conn, fake, "claude-haiku-5-5") == 0       # nothing left
    assert len(fake.calls) == 1


def test_tagger_respects_daily_limit(conn, http):
    _seed_catalog(conn, http)
    _add_post(conn, "p1", "Riftbound Jinx")
    conn.execute("INSERT INTO llm_usage (purpose, model, posts) VALUES ('tagging', 'm', 3000)")
    conn.commit()
    fake = FakeMessages({"posts": []})
    assert tagger.run(conn, fake, "m", daily_limit=3000) == 0
    assert fake.calls == []


def test_compute_buzz_deck_and_price_features():
    start, end = dt.date(2026, 11, 1), dt.date(2026, 11, 20)
    days = pd.date_range(start, end).date
    mentions = pd.DataFrame(
        [(1, d, 1, 1.0, 0.5) for d in days[:-1]] + [(1, days[-1], 10, 12.0, 9.0)],
        columns=["entity_id", "date", "mention_count", "weighted_mentions", "score_x_weight"])
    prices = pd.DataFrame([(1, d, 10.0) for d in days[:-3]] + [(1, days[-1], 10.5)],
                          columns=["entity_id", "date", "market"])
    decks = pd.DataFrame([(1, days[-1], 4)], columns=["entity_id", "date", "decks"])
    totals = pd.Series({d: 10.0 for d in days})
    df = signals.compute(mentions, prices, decks, totals, start, end)
    last = df[df.date == end].iloc[0]
    assert last.buzz_zscore > 5                        # 12 vs a flat baseline of 1 (std floored at 1)
    assert abs(last.price_change_7d - 0.05) < 1e-9     # 10.0 -> 10.5, gap days forward-filled
    assert last.deck_count_7d == 4 and abs(last.deck_share - 4 / 70) < 1e-9
    assert abs(last.sentiment_7d - (6 * 0.5 + 9.0) / (6 + 12)) < 1e-9
    assert last.alert_score > 5


def test_signals_run_and_alerts_to_discord(conn, http):
    _seed_catalog(conn, http)
    jinx = _entity(conn, "Jinx, Loose Cannon")
    today = dt.date(2026, 12, 10)
    conn.execute("INSERT INTO tcg_product (product_id, group_id, name, entity_id) VALUES (652771, 1, 'Jinx', %s)", (jinx,))
    for i in range(30):
        day = today - dt.timedelta(days=i)
        conn.execute("INSERT INTO price_snapshot (ts, product_id, source, sub_type, market) VALUES (%s, 652771, 'tcgplayer', 'Normal', 20)", (day,))
    for i in range(4):
        conn.execute("INSERT INTO deck_result (source, external_id, event_date, legend, cards) VALUES ('topdeck', %s, %s, 'Jinx', '[]')",
                     (f"t{i}", today - dt.timedelta(days=1)))
    noon = dt.datetime.combine(today, dt.time(12), dt.timezone.utc)
    for i in range(6):
        pid = _add_post(conn, f"b{i}", f"Riftbound Jinx deck is insane {i}", when=noon, likes=20)
        conn.execute("INSERT INTO mention (post_id, entity_id, method, model_version, stance, score, weight) "
                     "VALUES (%s, %s, 'llm', 'm:v1', 'bullish', 0.9, 3)", (pid, jinx))
    conn.commit()

    assert signals.run(conn, today=today) > 0
    row = conn.execute("SELECT buzz_zscore, deck_count_7d, market_price FROM signal_daily "
                       "WHERE entity_id = %s AND date = %s", (jinx, today)).fetchone()
    assert row[0] > 2.5 and row[1] == 4 and float(row[2]) == 20

    notes = FakeMessages(lambda kw: {"notes": [{"index": i, "note": "Players are calling the Jinx deck the best."}
                                               for i in range(len(json.loads(kw["messages"][0]["content"])))]})
    with respx.mock:
        hook = respx.post("https://discord.test/webhook").mock(return_value=httpx.Response(204))
        n = alerts.run(conn, http, "https://discord.test/webhook", alerts.Thresholds(), notes, "m",
                       "http://tower:8501", today=today)
        rules = {r[0] for r in conn.execute("SELECT rule FROM alert_log")}
        assert {"buzz_spike", "new_tech"} <= rules and n == hook.call_count
        body = json.loads(hook.calls[0].request.content)["content"]
        assert "Jinx" in body and "> Players are calling" in body and f"?entity={jinx}" in body
        # Second run the same day: nothing repeated.
        assert alerts.run(conn, http, "https://discord.test/webhook", alerts.Thresholds(), today=today) == 0


def test_collector_down_alert(conn):
    conn.execute("INSERT INTO collector_run (collector, started_at, status, error) "
                 "VALUES ('bluesky', now() - interval '2 days', 'error', 'HTTP 403')")
    conn.commit()
    found = alerts.collector_alerts(conn)
    assert len(found) == 1 and "bluesky" in found[0].message and "HTTP 403" in found[0].message


def test_translate_backlog(conn, http):
    _seed_catalog(conn, http)
    jinx = _entity(conn, "Jinx, Loose Cannon")
    pid = _add_post(conn, "j1", "Riftbound: Jinx est incroyable")
    conn.execute("UPDATE post SET tagged_at = now()")
    conn.execute("INSERT INTO mention (post_id, entity_id, method, stance, score) VALUES (%s, %s, 'llm', 'bullish', 0.9)",
                 (pid, jinx))
    conn.commit()
    fake = FakeMessages({"posts": [{"post_id": pid, "language": "fr", "english_text": "Riftbound: Jinx is incredible"}]})
    assert tagger.translate_backlog(conn, fake, "m") == 1
    assert conn.execute("SELECT lang_detected, text_en FROM post").fetchone() == ("fr", "Riftbound: Jinx is incredible")
    assert tagger.translate_backlog(conn, fake, "m") == 0
