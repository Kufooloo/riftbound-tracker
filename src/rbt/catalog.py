"""Card catalog sync from Riftcodex (https://riftcodex.com), a free community Riftbound API."""

from __future__ import annotations

import logging
from typing import Any, Iterator

import psycopg
from psycopg.types.json import Jsonb

from .db import tracked_run
from .http import Http
from .text import aliases_for_name

log = logging.getLogger(__name__)

BASE = "https://api.riftcodex.com"
PAGE_SIZE = 100


def _items(payload: Any) -> list[dict]:
    """Riftcodex's list envelope isn't documented, so accept a bare list or the common wrappers."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("items", "data", "results", "cards"):
            if isinstance(payload.get(key), list):
                return payload[key]
    raise ValueError(f"unexpected Riftcodex response shape: {type(payload).__name__}")


def iter_cards(http: Http) -> Iterator[dict]:
    page = 1
    while True:
        batch = _items(http.get_json(f"{BASE}/cards", params={"page": page, "size": PAGE_SIZE}))
        yield from batch
        if len(batch) < PAGE_SIZE:
            return
        page += 1
        if page > 200:  # safety stop: 20,000 cards is far beyond any real catalog
            raise RuntimeError("Riftcodex pagination did not end")


def card_row(card: dict) -> dict:
    cls = card.get("classification") or {}
    meta = card.get("metadata") or {}
    tcg = card.get("tcgplayer_id")
    return {
        "riftcodex_id": card["id"],
        "name": card["name"],
        "type": (cls.get("type") or "card").strip().lower(),
        "riftbound_id": card.get("riftbound_id"),
        "set_id": ((card.get("set") or {}).get("set_id") or "").lower() or None,
        "rarity": cls.get("rarity"),
        "domains": cls.get("domain") or None,
        "tcgplayer_product_id": int(tcg) if tcg and str(tcg).isdigit() else None,
        "alternate_art": bool(meta.get("alternate_art")),
        "data": card,
    }


def upsert_cards(conn: psycopg.Connection, cards: list[dict]) -> int:
    n = 0
    for card in cards:
        row = card_row(card)
        entity_id = conn.execute(
            """
            INSERT INTO entity (riftcodex_id, name, type, riftbound_id, set_id, rarity, domains,
                                tcgplayer_product_id, alternate_art, data, updated_at)
            VALUES (%(riftcodex_id)s, %(name)s, %(type)s, %(riftbound_id)s, %(set_id)s, %(rarity)s,
                    %(domains)s, %(tcgplayer_product_id)s, %(alternate_art)s, %(data)s, now())
            ON CONFLICT (riftcodex_id) DO UPDATE SET
                name = EXCLUDED.name, type = EXCLUDED.type, riftbound_id = EXCLUDED.riftbound_id,
                set_id = EXCLUDED.set_id, rarity = EXCLUDED.rarity, domains = EXCLUDED.domains,
                tcgplayer_product_id = EXCLUDED.tcgplayer_product_id,
                alternate_art = EXCLUDED.alternate_art, data = EXCLUDED.data, updated_at = now()
            RETURNING id
            """,
            {**row, "data": Jsonb(row["data"])},
        ).fetchone()[0]
        for alias in aliases_for_name(row["name"]):
            conn.execute(
                "INSERT INTO entity_alias (alias, entity_id, source) VALUES (%s, %s, 'catalog') "
                "ON CONFLICT DO NOTHING",
                (alias, entity_id),
            )
        n += 1
    # Link any already-known TCGplayer products to their card.
    conn.execute(
        """
        UPDATE tcg_product p SET entity_id = e.id
        FROM entity e
        WHERE e.tcgplayer_product_id = p.product_id AND p.entity_id IS DISTINCT FROM e.id
        """
    )
    return n


def sync_catalog(conn: psycopg.Connection, http: Http) -> int:
    with tracked_run(conn, "catalog") as run:
        cards = list(iter_cards(http))
        if not cards:
            raise RuntimeError("Riftcodex returned no cards")
        run.add(upsert_cards(conn, cards))
    return run.items
