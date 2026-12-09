"""TCGplayer prices via TCGCSV (https://tcgcsv.com), a free daily mirror of TCGplayer's API.

TCGCSV usage rules we follow: sync once per day and only when last-updated.txt changes,
sleep between requests, send a custom User-Agent, download each daily archive only once.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import tempfile
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

import psycopg
from psycopg.types.json import Jsonb

from .db import get_state, set_state, tracked_run
from .http import Http

log = logging.getLogger(__name__)

BASE = "https://tcgcsv.com"
ARCHIVE_URL = BASE + "/archive/tcgplayer/prices-{date}.ppmd.7z"
SOURCE = "tcgplayer"


def _results(payload: dict) -> list[dict]:
    if not payload.get("success", True):
        raise RuntimeError(f"TCGCSV error: {payload.get('errors')}")
    return payload.get("results") or []


def parse_last_updated(text: str) -> dt.datetime:
    value = text.strip().replace("Z", "+00:00")
    stamp = dt.datetime.fromisoformat(value)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.timezone.utc)


def find_category_id(http: Http, name: str) -> int:
    cats = _results(http.get_json(f"{BASE}/tcgplayer/categories"))
    wanted = name.lower()
    matches = [c for c in cats if wanted in (c.get("name") or "").lower()
               or wanted in (c.get("displayName") or "").lower()]
    if not matches:
        raise RuntimeError(f"no TCGCSV category matching {name!r}; set TCGCSV_CATEGORY_ID")
    if len(matches) > 1:
        names = ", ".join(f"{c['categoryId']}={c.get('name')}" for c in matches)
        raise RuntimeError(f"several TCGCSV categories match {name!r} ({names}); set TCGCSV_CATEGORY_ID")
    return int(matches[0]["categoryId"])


def _money(value: Any) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value)).quantize(Decimal("0.01"))


def price_rows(day: dt.date, prices: Iterable[dict]) -> list[tuple]:
    rows = []
    for p in prices:
        if p.get("productId") is None:
            continue
        rows.append((
            day, int(p["productId"]), SOURCE, p.get("subTypeName") or "",
            _money(p.get("marketPrice")), _money(p.get("lowPrice")), _money(p.get("midPrice")),
            _money(p.get("highPrice")), _money(p.get("directLowPrice")),
        ))
    return rows


def write_prices(conn: psycopg.Connection, rows: list[tuple]) -> int:
    if not rows:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO price_snapshot (ts, product_id, source, sub_type, market, low, mid, high, direct_low)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (ts, product_id, source, sub_type) DO UPDATE SET
                market = EXCLUDED.market, low = EXCLUDED.low, mid = EXCLUDED.mid,
                high = EXCLUDED.high, direct_low = EXCLUDED.direct_low
            """,
            rows,
        )
    return len(rows)


def write_products(conn: psycopg.Connection, group: dict, products: list[dict]) -> int:
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO tcg_product (product_id, group_id, group_name, name, clean_name, url, extended,
                                     entity_id, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s,
                    (SELECT id FROM entity WHERE tcgplayer_product_id = %s ORDER BY id LIMIT 1), now())
            ON CONFLICT (product_id) DO UPDATE SET
                group_id = EXCLUDED.group_id, group_name = EXCLUDED.group_name, name = EXCLUDED.name,
                clean_name = EXCLUDED.clean_name, url = EXCLUDED.url, extended = EXCLUDED.extended,
                entity_id = COALESCE(EXCLUDED.entity_id, tcg_product.entity_id), updated_at = now()
            """,
            [
                (int(p["productId"]), int(group["groupId"]), group.get("name"), p.get("name") or "",
                 p.get("cleanName"), p.get("url"), Jsonb(p.get("extendedData") or []), int(p["productId"]))
                for p in products
            ],
        )
    return len(products)


def sync_daily(conn: psycopg.Connection, http: Http, category_id: int | None,
               category_name: str, force: bool = False) -> int:
    """Pull today's products and prices if TCGCSV has published a new update."""
    stamp = parse_last_updated(http.request("GET", f"{BASE}/last-updated.txt").raise_for_status().text)
    last = get_state(conn, "tcgcsv.last_updated")
    if not force and last and parse_last_updated(last) >= stamp:
        log.info("TCGCSV not updated since %s, skipping", last)
        return 0

    with tracked_run(conn, "prices_tcgplayer") as run:
        cat = category_id or find_category_id(http, category_name)
        set_state(conn, "tcgcsv.category_id", cat)
        day = stamp.date()
        for group in _results(http.get_json(f"{BASE}/tcgplayer/{cat}/groups")):
            gid = group["groupId"]
            write_products(conn, group, _results(http.get_json(f"{BASE}/tcgplayer/{cat}/{gid}/products")))
            run.add(write_prices(conn, price_rows(day, _results(
                http.get_json(f"{BASE}/tcgplayer/{cat}/{gid}/prices")))))
        set_state(conn, "tcgcsv.last_updated", stamp.isoformat())
    return run.items


def read_archive(path: Path, day: dt.date, category_id: int) -> list[dict]:
    """Return all price records for one category from a TCGCSV daily archive."""
    import py7zr  # imported lazily: only the backfill needs it

    prefix = f"{day.isoformat()}/{category_id}/"
    with py7zr.SevenZipFile(path, "r") as archive:
        targets = [n for n in archive.getnames() if n.startswith(prefix) and n.endswith("/prices")]
        if not targets:
            return []
    out: list[dict] = []
    with tempfile.TemporaryDirectory() as tmp, py7zr.SevenZipFile(path, "r") as archive:
        archive.extract(path=tmp, targets=targets)
        for name in targets:
            payload = json.loads((Path(tmp) / name).read_text())
            out.extend(_results(payload))
    return out


def backfill(conn: psycopg.Connection, http: Http, category_id: int, start: dt.date,
             end: dt.date | None = None, pause: float = 15.0, throttle_wait: int = 660,
             max_throttles: int = 3, sleep=time.sleep) -> int:
    """Load daily price archives from start to end (default yesterday), once per missing day."""
    end = end or (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1))
    have = {r[0] for r in conn.execute(
        "SELECT DISTINCT ts FROM price_snapshot WHERE source = %s AND ts BETWEEN %s AND %s",
        (SOURCE, start, end),
    )}
    total = 0
    throttled = 0
    day = start
    with tempfile.TemporaryDirectory() as tmp:
        while day <= end:
            if day in have:
                day += dt.timedelta(days=1)
                continue
            dest = Path(tmp) / f"{day}.7z"
            resp = http.request("GET", ARCHIVE_URL.format(date=day.isoformat()), retries=0)
            if resp.status_code == 429:
                # TCGCSV throttles an IP for about 10 minutes; wait it out rather than hammering it.
                throttled += 1
                if throttled > max_throttles:
                    raise RuntimeError(f"TCGCSV kept throttling at {day}; re-run backfill later to resume")
                log.warning("TCGCSV throttled us at %s; waiting %d minutes (resumes automatically)",
                            day, throttle_wait // 60)
                sleep(throttle_wait)
                continue
            throttled = 0
            if resp.status_code == 404:
                log.info("no archive for %s", day)
            else:
                resp.raise_for_status()
                dest.write_bytes(resp.content)
                rows = price_rows(day, read_archive(dest, day, category_id))
                total += write_prices(conn, rows)
                conn.commit()
                dest.unlink()
                log.info("backfilled %s: %d rows", day, len(rows))
            day += dt.timedelta(days=1)
            sleep(pause)
    return total
