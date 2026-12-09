"""Command-line entry point: `rbt <command>`."""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys

from . import catalog, db, prices
from .collectors import bluesky, topdeck, youtube
from .config import Settings, load
from .http import Http

log = logging.getLogger("rbt")


def _conn_http(settings: Settings):
    return db.connect(settings.database_url), Http(settings.user_agent)


def run_job(name: str, settings: Settings | None = None, **kwargs) -> int:
    """Run one job with its own connection. Used by the CLI and the scheduler."""
    settings = settings or load()
    conn, http = _conn_http(settings)
    try:
        if name == "catalog":
            return catalog.sync_catalog(conn, http)
        if name == "prices":
            return prices.sync_daily(conn, http, settings.tcgcsv_category_id,
                                     settings.tcgcsv_category_name, force=kwargs.get("force", False))
        if name == "bluesky":
            return bluesky.collect(conn, http, settings.bluesky_queries,
                                   settings.bluesky_handle, settings.bluesky_app_password)
        if name == "youtube":
            return youtube.collect(conn, http, settings.youtube_api_key, settings.youtube_queries,
                                   settings.youtube_comment_days)
        if name == "decks":
            return topdeck.collect(conn, http, settings.topdeck_api_key, settings.topdeck_formats)
        raise ValueError(f"unknown job {name}")
    finally:
        http.close()
        conn.close()


def cmd_status(settings: Settings) -> None:
    conn = db.connect(settings.database_url)
    try:
        counts = conn.execute(
            """
            SELECT (SELECT count(*) FROM entity), (SELECT count(*) FROM tcg_product),
                   (SELECT count(*) FROM price_snapshot), (SELECT min(ts) FROM price_snapshot),
                   (SELECT max(ts) FROM price_snapshot), (SELECT count(*) FROM post),
                   (SELECT count(*) FROM mention), (SELECT count(*) FROM deck_result)
            """
        ).fetchone()
        labels = ["entities", "tcg products", "price rows", "first price day", "last price day",
                  "posts", "mentions", "decklists"]
        for label, value in zip(labels, counts):
            print(f"{label:>16}: {value}")
        print("\nlatest runs:")
        for row in conn.execute(
            """
            SELECT DISTINCT ON (collector) collector, started_at, status, items, error
            FROM collector_run ORDER BY collector, started_at DESC
            """
        ):
            collector, started, status, items, error = row
            line = f"  {collector:<18} {started:%Y-%m-%d %H:%M} {status:<6} {items} items"
            print(line + (f"  ({error[:120]})" if error else ""))
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rbt", description="Riftbound sentiment and price tracker")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db", help="create or update database tables")
    sub.add_parser("catalog", help="sync the card catalog from Riftcodex")
    p = sub.add_parser("prices", help="sync today's TCGplayer prices from TCGCSV")
    p.add_argument("--force", action="store_true", help="sync even if TCGCSV has not updated")
    b = sub.add_parser("backfill", help="load past daily TCGplayer prices from TCGCSV archives")
    b.add_argument("--start", required=True, type=dt.date.fromisoformat, help="YYYY-MM-DD")
    b.add_argument("--end", type=dt.date.fromisoformat, help="YYYY-MM-DD, default yesterday")
    sub.add_parser("bluesky", help="collect Bluesky posts")
    sub.add_parser("youtube", help="collect YouTube videos and comments")
    sub.add_parser("decks", help="collect tournament decklists from TopDeck.gg")
    sub.add_parser("run-once", help="run every collector once")
    sub.add_parser("schedule", help="run all collectors on their schedule (container default)")
    sub.add_parser("status", help="show row counts and the latest run of each collector")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = load()

    if args.cmd == "init-db":
        conn = db.connect(settings.database_url)
        db.apply_schema(conn)
        conn.close()
        print("database ready")
    elif args.cmd in ("catalog", "bluesky", "youtube", "decks"):
        print(f"{args.cmd}: {run_job(args.cmd, settings)} items")
    elif args.cmd == "prices":
        print(f"prices: {run_job('prices', settings, force=args.force)} rows")
    elif args.cmd == "backfill":
        conn, http = _conn_http(settings)
        try:
            cat = settings.tcgcsv_category_id or prices.find_category_id(http, settings.tcgcsv_category_name)
            print(f"backfill: {prices.backfill(conn, http, cat, args.start, args.end)} rows")
        finally:
            http.close()
            conn.close()
    elif args.cmd == "run-once":
        failed = False
        for job in ("catalog", "prices", "bluesky", "youtube", "decks"):
            try:
                print(f"{job}: {run_job(job, settings)}")
            except Exception:  # keep going so one broken source doesn't block the rest
                log.exception("%s failed", job)
                failed = True
        return 1 if failed else 0
    elif args.cmd == "schedule":
        from .scheduler import run_forever
        run_forever(settings)
    elif args.cmd == "status":
        cmd_status(settings)
    return 0


if __name__ == "__main__":
    sys.exit(main())
