"""Tournament decklists from the TopDeck.gg API (https://topdeck.gg/docs/tournaments-v2).

Free API key from https://topdeck.gg/developers. TopDeck's developer terms require a visible
credit and link to TopDeck.gg wherever the data is shown, and forbid selling the data.
Player names are deliberately not requested or stored.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from ..db import get_state, set_state, tracked_run
from ..http import Http

log = logging.getLogger(__name__)

API = "https://topdeck.gg/api/v2/tournaments"
GAME = "Riftbound"
COLUMNS = ["decklist", "wins", "losses", "draws"]
FIRST_RUN_LOOKBACK = dt.timedelta(days=30)
OVERLAP = dt.timedelta(days=3)   # events finish and publish decks a little after they start

_LINE = re.compile(r"^\s*(\d+)\s*x?\s+(.+?)\s*$", re.IGNORECASE)


def parse_decklist_text(text: str | None) -> list[dict]:
    """Parse plain '3 Card Name' lines. Section headers and URLs are skipped."""
    if not text or text.strip().lower().startswith("http"):
        return []
    cards = []
    section = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = _LINE.match(line)
        if m:
            cards.append({"count": int(m.group(1)), "name": m.group(2), "section": section})
        elif line.endswith(":") or line.startswith("~") or line.startswith("#"):
            section = line.strip(":~# ").strip() or None
    return cards


def cards_from_deckobj(deck_obj: Any) -> list[dict]:
    """deckObj's inner shape isn't documented; accept {section: {name: count | {count: n}}}."""
    if not isinstance(deck_obj, dict):
        return []
    cards = []
    for section, entries in deck_obj.items():
        if not isinstance(entries, dict):
            continue
        for name, value in entries.items():
            if isinstance(value, dict):
                count = value.get("count") or value.get("quantity") or 1
            elif isinstance(value, (int, float)):
                count = value
            else:
                count = 1
            cards.append({"count": int(count), "name": name, "section": section})
    return cards


def deck_rows(tournament: dict) -> list[dict]:
    standings = tournament.get("standings") or []
    tid = str(tournament["TID"])
    start = tournament.get("startDate")
    event_date = dt.datetime.fromtimestamp(start, dt.timezone.utc).date() if start else None
    rows = []
    for placement, s in enumerate(standings, start=1):
        cards = cards_from_deckobj(s.get("deckObj")) or parse_decklist_text(s.get("decklist"))
        if not cards and not s.get("decklist"):
            continue
        rows.append({
            "source": "topdeck",
            "external_id": f"{tid}:{placement}",
            "tournament_id": tid,
            "event": tournament.get("tournamentName"),
            "event_date": event_date,
            "format": tournament.get("format"),
            "players_count": len(standings),
            "placement": placement,
            "legend": s.get("leader"),
            "archetype": s.get("archetype"),
            "wins": s.get("wins"),
            "losses": s.get("losses"),
            "draws": s.get("draws"),
            "decklist_raw": s.get("decklist"),
            "cards": cards,
            "url": f"https://topdeck.gg/event/{tid}",
        })
    return rows


def save_decks(conn: psycopg.Connection, rows: list[dict]) -> int:
    new = 0
    for r in rows:
        inserted = conn.execute(
            """
            INSERT INTO deck_result (source, external_id, tournament_id, event, event_date, format,
                                     players_count, placement, legend, archetype, wins, losses, draws,
                                     decklist_raw, cards, url)
            VALUES (%(source)s, %(external_id)s, %(tournament_id)s, %(event)s, %(event_date)s, %(format)s,
                    %(players_count)s, %(placement)s, %(legend)s, %(archetype)s, %(wins)s, %(losses)s,
                    %(draws)s, %(decklist_raw)s, %(cards)s, %(url)s)
            ON CONFLICT (source, external_id) DO UPDATE SET
                legend = EXCLUDED.legend, archetype = EXCLUDED.archetype, wins = EXCLUDED.wins,
                losses = EXCLUDED.losses, draws = EXCLUDED.draws, decklist_raw = EXCLUDED.decklist_raw,
                cards = EXCLUDED.cards
            RETURNING (xmax = 0)
            """,
            {**r, "cards": Jsonb(r["cards"])},
        ).fetchone()[0]
        new += int(inserted)
    return new


def collect(conn: psycopg.Connection, http: Http, api_key: str | None, formats: list[str]) -> int:
    if not api_key:
        log.info("TOPDECK_API_KEY not set, skipping TopDeck.gg")
        return 0
    with tracked_run(conn, "topdeck") as run:
        now = dt.datetime.now(dt.timezone.utc)
        headers = {"Authorization": api_key, "Content-Type": "application/json"}
        for fmt in formats:
            key = f"topdeck.until.{fmt}"
            last = get_state(conn, key)
            start = (dt.datetime.fromisoformat(last) - OVERLAP) if last else now - FIRST_RUN_LOOKBACK
            body = {"game": GAME, "format": fmt, "start": int(start.timestamp()),
                    "end": int(now.timestamp()), "columns": COLUMNS}
            # The search endpoint allows 5 calls a minute; one call per format per run is far below that.
            tournaments = _post(http, body, headers)
            for t in tournaments:
                run.add(save_decks(conn, deck_rows(t)))
            set_state(conn, key, now.isoformat())
            conn.commit()
    return run.items


def _post(http: Http, body: dict, headers: dict) -> list[dict]:
    resp = http.request("POST", API, json=body, headers=headers)
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, list) else []
