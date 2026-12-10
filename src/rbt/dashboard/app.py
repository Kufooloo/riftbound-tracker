"""Streamlit dashboard. Run with: streamlit run src/rbt/dashboard/app.py"""

from __future__ import annotations

import datetime as dt

import pandas as pd
import psycopg
import streamlit as st

from rbt.config import load

st.set_page_config(page_title="Riftbound tracker", layout="wide")
SETTINGS = load()


@st.cache_resource
def conn() -> psycopg.Connection:
    return psycopg.connect(SETTINGS.database_url, autocommit=True)


@st.cache_data(ttl=300)
def query(sql: str, params: tuple = ()) -> pd.DataFrame:
    cur = conn().execute(sql, params)
    cols = [c.name for c in cur.description]
    return pd.DataFrame(cur.fetchall(), columns=cols)


def execute(sql: str, params: tuple = ()) -> None:
    conn().execute(sql, params)
    st.cache_data.clear()


def pct(v) -> str:
    return "" if v is None or pd.isna(v) else f"{v:+.0%}"


def latest_date():
    df = query("SELECT max(date) AS d FROM signal_daily")
    return df.d.iloc[0] if not df.empty else None


# ---------- views ----------

def movers() -> None:
    d = latest_date()
    if d is None:
        st.info("No signals yet. They are built every 3 hours once posts are tagged and prices are loaded.")
        return
    st.caption(f"Signals for {d}. Alert score rises when buzz and tournament play jump while the price is flat.")
    min_price = st.slider("Minimum market price ($)", 0.0, 50.0, 1.0, 0.5)
    df = query("""
        SELECT e.id, e.name, e.type, s.alert_score, s.buzz_zscore, s.mentions_7d, s.sentiment_7d,
               s.deck_count_7d, s.deck_share, s.market_price, s.price_change_7d,
               s.price_low_30d, s.price_high_30d
        FROM signal_daily s JOIN entity e ON e.id = s.entity_id
        WHERE s.date = %s ORDER BY s.alert_score DESC NULLS LAST LIMIT 300
    """, (d,))
    df = df[(df.market_price.fillna(0).astype(float) >= min_price) | (min_price == 0)]
    show = pd.DataFrame({
        "Card": df.name, "Type": df.type, "Alert score": df.alert_score.round(2),
        "Buzz z": df.buzz_zscore.round(1), "Mentions 7d": df.mentions_7d.fillna(0).astype(int),
        "Sentiment 7d": df.sentiment_7d.round(2), "Top decks 7d": df.deck_count_7d.fillna(0).astype(int),
        "Deck share": df.deck_share.map(lambda v: f"{v:.1%}" if pd.notna(v) else ""),
        "Price": df.market_price.astype(float).round(2), "7d change": df.price_change_7d.map(pct),
        "30d low": df.price_low_30d.astype(float).round(2), "30d high": df.price_high_30d.astype(float).round(2),
    })
    st.dataframe(show.head(100), hide_index=True, width="stretch")
    pick = st.selectbox("Open card", [""] + df.name.head(100).tolist())
    if pick:
        st.query_params["entity"] = str(int(df[df.name == pick].id.iloc[0]))
        st.rerun()


def entity_options() -> pd.DataFrame:
    return query("""
        SELECT DISTINCT ON (e.name) e.id, e.name, e.type FROM entity e
        WHERE EXISTS (SELECT 1 FROM tcg_product t WHERE t.entity_id = e.id)
           OR EXISTS (SELECT 1 FROM mention m WHERE m.entity_id = e.id AND m.method = 'llm')
        ORDER BY e.name, e.alternate_art, e.id
    """)


def card_page() -> None:
    opts = entity_options()
    if opts.empty:
        st.info("No cards loaded yet.")
        return
    current = st.query_params.get("entity")
    ids = opts.id.tolist()
    index = ids.index(int(current)) if current and current.isdigit() and int(current) in ids else 0
    label = st.selectbox("Card or legend", range(len(ids)), index=index,
                         format_func=lambda i: f"{opts.name.iloc[i]} ({opts.type.iloc[i]})")
    eid = int(ids[label])
    st.query_params["entity"] = str(eid)

    prices = query("""
        SELECT s.ts AS date, s.sub_type, s.market, s.low
        FROM price_snapshot s JOIN tcg_product t ON t.product_id = s.product_id
        WHERE t.entity_id = %s AND s.source = 'tcgplayer' ORDER BY s.ts
    """, (eid,))
    sig = query("""
        SELECT date, mention_count, weighted_mentions, weighted_sentiment, buzz_zscore, deck_count_7d,
               market_price, price_low_30d, price_high_30d, alert_score
        FROM signal_daily WHERE entity_id = %s ORDER BY date
    """, (eid,))

    if not sig.empty:
        last = sig.iloc[-1]
        c = st.columns(4)
        c[0].metric("Market price", f"${float(last.market_price):,.2f}" if pd.notna(last.market_price) else "n/a")
        if pd.notna(last.price_low_30d) and pd.notna(last.price_high_30d) and pd.notna(last.market_price):
            lo, hi, p = float(last.price_low_30d), float(last.price_high_30d), float(last.market_price)
            where = 0.5 if hi == lo else (p - lo) / (hi - lo)
            c[1].metric("Within 30-day range", f"{where:.0%} of the way from low to high")
        c[2].metric("Alert score", f"{last.alert_score:.2f}" if pd.notna(last.alert_score) else "n/a")
        c[3].metric("Top decks (7 days)", int(last.deck_count_7d or 0))

    if not prices.empty:
        st.subheader("Price (TCGplayer market, USD)")
        wide = prices.pivot_table(index="date", columns="sub_type", values="market", aggfunc="first").astype(float)
        st.line_chart(wide)
    if not sig.empty:
        st.subheader("Chatter (weighted mentions per day) and sentiment")
        st.bar_chart(sig.set_index("date")[["weighted_mentions"]].astype(float))
        st.line_chart(sig.set_index("date")[["weighted_sentiment"]].astype(float))

    st.subheader("Top posts, last 14 days")
    posts = query("""
        SELECT p.created_at, p.source, m.stance, round(m.score::numeric, 2) AS score, m.reason,
               round(m.weight::numeric, 1) AS weight, p.lang_detected AS lang,
               left(coalesce(p.text_en, coalesce(p.title || ': ', '') || p.text), 280) AS text, p.url
        FROM mention m JOIN post p ON p.id = m.post_id
        WHERE m.entity_id = %s AND m.method = 'llm' AND p.created_at > now() - interval '14 days'
        ORDER BY m.weight DESC NULLS LAST LIMIT 30
    """, (eid,))
    st.dataframe(posts, hide_index=True, width="stretch",
                 column_config={"url": st.column_config.LinkColumn("link")})


def legends() -> None:
    d = latest_date()
    if d is None:
        st.info("No signals yet.")
        return
    since = d - dt.timedelta(days=60)
    df = query("""
        SELECT s.date, e.name, s.sentiment_7d, s.deck_share
        FROM signal_daily s JOIN entity e ON e.id = s.entity_id
        WHERE e.type = 'legend' AND s.date >= %s
    """, (since,))
    if df.empty:
        st.info("No legend signals yet.")
        return
    top = (df[df.date == d].sort_values("deck_share", ascending=False).name.head(8).tolist())
    chosen = st.multiselect("Legends", sorted(df.name.unique()), default=top)
    sub = df[df.name.isin(chosen)]
    st.subheader("Share of top decks (7-day rolling)")
    st.line_chart(sub.pivot_table(index="date", columns="name", values="deck_share").astype(float))
    st.subheader("Sentiment (7-day weighted)")
    st.line_chart(sub.pivot_table(index="date", columns="name", values="sentiment_7d").astype(float))


def review() -> None:
    acc = query("""
        SELECT count(*) AS n,
               avg(CASE WHEN h.relevant AND h.stance = m.stance THEN 1.0
                        WHEN NOT h.relevant THEN 0.0 ELSE 0.0 END) AS stance_acc,
               avg(CASE WHEN h.relevant THEN 1.0 ELSE 0.0 END) AS precision
        FROM human_label h JOIN mention m ON m.post_id = h.post_id AND m.entity_id = h.entity_id AND m.method = 'llm'
    """)
    n = int(acc.n.iloc[0] or 0)
    c = st.columns(3)
    c[0].metric("Labels so far", n, help="Aim for 200 to 300.")
    if n:
        c[1].metric("Tag is right (precision)", f"{acc.precision.iloc[0]:.0%}")
        c[2].metric("Tag and stance right", f"{acc.stance_acc.iloc[0]:.0%}")

    english_only = st.toggle("English posts only", value=False,
                             help="Off: non-English posts are shown with Claude's English translation.")
    todo = query("""
        SELECT p.id, p.source, coalesce(p.title || ': ', '') || p.text AS text, p.text_en, p.lang_detected,
               p.url, e.id AS entity_id, e.name, m.stance, m.score, m.reason
        FROM mention m JOIN post p ON p.id = m.post_id JOIN entity e ON e.id = m.entity_id
        WHERE m.method = 'llm' AND NOT EXISTS (
            SELECT 1 FROM human_label h WHERE h.post_id = m.post_id AND h.entity_id = m.entity_id)
          AND (NOT %s OR coalesce(p.lang_detected, 'en') = 'en')
        ORDER BY md5(p.id::text) LIMIT 10
    """, (english_only,))
    if todo.empty:
        st.success("Nothing left to review.")
        return
    for _, r in todo.iterrows():
        with st.container(border=True):
            lang = r.lang_detected or "?"
            st.markdown(f"**{r['name']}** tagged **{r.stance}** ({r.score:+.2f}, {r.reason}) · {r.source} · {lang}")
            if r.text_en:
                st.write(r.text_en[:800])
                with st.expander(f"Original ({lang})"):
                    st.write(r.text[:800])
            else:
                st.write(r.text[:800])
            if r.url:
                st.markdown(f"[open post]({r.url})")
            key = f"{r.id}-{r.entity_id}"
            verdict = st.radio("Your call", ["bullish", "bearish", "neutral", "not about this card"],
                               index=["bullish", "bearish", "neutral"].index(r.stance), key=key, horizontal=True)
            if st.button("Save", key="save-" + key):
                relevant = verdict != "not about this card"
                execute("""
                    INSERT INTO human_label (post_id, entity_id, relevant, stance) VALUES (%s, %s, %s, %s)
                    ON CONFLICT (post_id, entity_id) DO UPDATE SET relevant = EXCLUDED.relevant,
                        stance = EXCLUDED.stance, labeled_at = now()
                """, (int(r.id), int(r.entity_id), relevant, verdict if relevant else None))
                st.rerun()

    with st.expander("Add an alias (nickname, misspelling or deck name)"):
        opts = entity_options()
        alias = st.text_input("Alias")
        i = st.selectbox("Points to", range(len(opts)), format_func=lambda i: opts.name.iloc[i])
        if st.button("Add alias") and alias.strip():
            from rbt.text import normalize
            execute("INSERT INTO entity_alias (alias, entity_id, source) VALUES (%s, %s, 'manual') "
                    "ON CONFLICT DO NOTHING", (normalize(alias), int(opts.id.iloc[i])))
            st.success("Added. New posts will match it.")


def health() -> None:
    st.subheader("Recent alerts")
    st.dataframe(query("SELECT created_at, rule, message, note, sent FROM alert_log ORDER BY created_at DESC LIMIT 100"),
                 hide_index=True, width="stretch")
    st.subheader("Collectors")
    st.dataframe(query("""
        SELECT DISTINCT ON (collector) collector, started_at, status, items, error
        FROM collector_run ORDER BY collector, started_at DESC
    """), hide_index=True, width="stretch")
    st.subheader("LLM usage, last 30 days")
    st.dataframe(query("""
        SELECT date_trunc('day', at)::date AS day, purpose, model, sum(posts) AS posts,
               sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens,
               sum(cache_read_tokens) AS cache_read_tokens
        FROM llm_usage WHERE at > now() - interval '30 days' GROUP BY 1, 2, 3 ORDER BY 1 DESC
    """), hide_index=True, width="stretch")


PAGES = {"Movers": movers, "Card": card_page, "Legends": legends, "Review": review, "Alerts and health": health}
default = "Card" if st.query_params.get("entity") else "Movers"
page = st.sidebar.radio("View", list(PAGES), index=list(PAGES).index(default))
st.title(f"Riftbound tracker: {page}")
PAGES[page]()
st.sidebar.markdown("---")
st.sidebar.markdown("Prices: TCGplayer via [TCGCSV](https://tcgcsv.com). "
                    "Tournament data from [TopDeck.gg](https://topdeck.gg). "
                    "Card data: [Riftcodex](https://riftcodex.com).")
